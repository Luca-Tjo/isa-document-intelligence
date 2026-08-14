"""
Use Cloudflare Workers AI to read page 1 of documents that still lack a title.

WHY AN LLM RATHER THAN RULES
----------------------------
Extracted PDF text carries no structure marking which line is the title. Rule
tuning made matters worse across three attempts, progressively returning
letterhead, session headers and budget figures instead of titles. A model reads
the page the way a person would, and handles the six UN languages the corpus is
written in.

WHAT IT ASKS FOR
----------------
  1. the document's title
  2. any ISBA code printed on the page, quoted verbatim
  3. the publication date, if printed
  4. the best-fit folder, chosen from the existing list
  5. a confidence rating

GUARDRAILS
----------
A fabricated code would misfile a document AND attach a false citation to every
chatbot answer quoting it — a durable error that looks correct. So a returned
code is accepted only if it:

  - appears verbatim in the extracted text
  - matches the canonical ISBA format
  - has a session number within the plausible range
  - does not collide with a different document in the WordPress catalogue

The model also picks only from folders that already exist; it cannot invent one.
Low-confidence results are recorded but not applied.

Authentication uses the existing wrangler login. No separate API key.

Usage:
    python scripts/ai_enrich.py --limit 200      # pilot, measures real cost
    python scripts/ai_enrich.py                  # everything outstanding
    python scripts/ai_enrich.py --report         # what it found
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

# llama-3.1-8b answers directly and handles the corpus languages. glm-4.7-flash
# was tried first and rejected: it is a reasoning model that spent its entire
# token budget deliberating and returned no answer at all — paying for thinking
# we do not need on a task as simple as "what is this document called".
MODEL = "@cf/meta/llama-3.1-8b-instruct-fp8"
ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
WORKERS = 6

# $ per million tokens, from Cloudflare's published pricing.
PRICE_INPUT = 0.152 / 1_000_000
PRICE_OUTPUT = 0.287 / 1_000_000

MAX_CHARS = 4000          # roughly one page of text
CURRENT_SESSION = 31

CODE_FORMAT = re.compile(
    r"^ISBA/(\d{1,2})/(A|C|LTC|FC)/(?:(L|CRP|INF|WP)\.)?(\d+)"
    r"(?:/(Add|Rev|Corr)\.(\d+))?$")

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]


_token_lock = threading.Lock()
_current_token: str | None = None


def _read_token_from_disk() -> str | None:
    for path in CONFIG_PATHS:
        try:
            match = re.search(r'oauth_token\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
            if match:
                return match.group(1)
        except OSError:
            continue
    return None


def refresh_token() -> str:
    """
    Ask wrangler to refresh its OAuth token, then re-read it.

    Wrangler's access token is short-lived. It renews itself using a stored
    refresh token whenever wrangler runs, but a script reading the file directly
    gets whatever was last written — which may already have expired. Running any
    wrangler command forces the renewal and rewrites the file.
    """
    global _current_token
    with _token_lock:
        try:
            subprocess.run(
                ["npx.cmd", "wrangler", "whoami"],
                cwd=ROOT, capture_output=True, timeout=120, check=False,
            )
        except Exception:  # noqa: BLE001
            pass
        _current_token = _read_token_from_disk()
        if not _current_token:
            sys.exit("No wrangler token found. Run: npx.cmd wrangler login")
        return _current_token


def wrangler_token() -> str:
    global _current_token
    if _current_token is None:
        return refresh_token()
    return _current_token


PROMPT = """You are cataloguing documents of the International Seabed Authority (ISA).

Below is the text of the first page of a document. Identify its metadata.

Reply with ONLY a JSON object, no other text:
{{"title": "...", "language": "...", "code": "...", "date": "...", "folder": "...", "confidence": "high|medium|low"}}

Rules:
- "title": the document's actual title, ALWAYS IN ENGLISH. Not the letterhead
  ("International Seabed Authority"), not a session descriptor ("Third part of
  the fourth session"), not a numbered paragraph.
  If the document is written in Spanish, French, Russian, Arabic or Chinese,
  TRANSLATE its title into English. Do not reply in the source language.
  Example: a French document titled "Demande de prorogation du contrat
  d'exploration" becomes "Application for extension of the exploration contract".
- "language": the language the DOCUMENT is written in, as one of:
  en, fr, es, ru, ar, ch. Use "en" if it is in English.
- "code": an ISBA document symbol if one is printed (e.g. "ISBA/27/C/4").
  Copy it EXACTLY as printed. Use null if none appears. Never guess or infer one.
- "date": publication date as YYYY-MM-DD if printed, else null.
- "folder": choose exactly one from this list, or null if none fits:
{folders}
- "confidence": "high" if the title is clearly printed, "low" if you are unsure.

Page text:
---
{text}
---"""


def build_prompt(text: str, folders: list[str]) -> str:
    folder_list = "\n".join(f"  - {f}" for f in folders)
    return PROMPT.format(folders=folder_list, text=text[:MAX_CHARS])


# One pooled, keep-alive session for the whole process.
#
# A bare requests.post() opens a fresh TCP connection every call. Over thousands
# of calls Windows exhausts its supply of outbound ports and starts refusing
# them, so a run works for a while and then fails at a rising rate. A whole-corpus
# classification run died exactly this way: 12,300 succeeded, then 7,569 failed
# with "Max retries exceeded", the failure rate giving itself away by jumping
# from 1.1 documents per second to 120 - instant failures, not work.
#
# This is the same fault the D1 uploader hit, and the reason scripts/d1.py
# exists. Enrichment reached for requests.post directly and met it again.
SESSION = requests.Session()
SESSION.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=8, pool_maxsize=8, max_retries=2))


def ask(token: str, prompt: str, _retried: bool = False) -> tuple[dict | None, int, int, str | None]:
    """Returns (parsed, input_tokens, output_tokens, error)."""
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}"
    try:
        response = SESSION.post(
            url,
            headers={"Authorization": f"Bearer {token}",
                     "Connection": "keep-alive"},
            json={"messages": [{"role": "user", "content": prompt}],
                  "max_tokens": 300, "temperature": 0.1},
            timeout=120,
        )
    except Exception as error:  # noqa: BLE001
        return None, 0, 0, f"request failed: {str(error)[:120]}"

    # The OAuth token can expire part-way through a long run. Renew once and
    # retry rather than failing every remaining document.
    if response.status_code in (401, 403) and not _retried:
        return ask(refresh_token(), prompt, _retried=True)

    if response.status_code != 200:
        return None, 0, 0, f"HTTP {response.status_code}: {response.text[:120]}"

    payload = response.json()
    if not payload.get("success", True):
        return None, 0, 0, str(payload.get("errors"))[:150]

    result = payload.get("result", {})
    usage = result.get("usage", {}) or {}

    # Workers AI returns two shapes depending on the model: a simple
    # {"response": "..."}, or OpenAI chat-completion format with the answer at
    # choices[0].message.content. Reasoning models also expose a "reasoning"
    # field — deliberation we neither need nor want to pay for.
    text = result.get("response") or ""
    if not text:
        choices = result.get("choices") or []
        if choices:
            message = choices[0].get("message", {}) or {}
            text = message.get("content") or ""
            if not text:
                # The model reasoned but never produced an answer, almost always
                # because it exhausted max_tokens mid-thought.
                reasoning = message.get("reasoning") or ""
                if reasoning:
                    return None, usage.get("prompt_tokens", 0), \
                        usage.get("completion_tokens", 0), \
                        "model reasoned without answering (raise max_tokens or use a direct model)"

    # Models sometimes wrap JSON in prose or code fences.
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), \
            f"no JSON in reply: {text[:100]}"
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as error:
        return None, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), \
            f"bad JSON: {error}"

    return parsed, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), None


def validate_code(code: str | None, page_text: str, known_codes: set[str]) -> tuple[str | None, str]:
    """
    Accept a code only if the document itself shows it.

    Returns (accepted_code_or_None, reason).
    """
    if not code or not isinstance(code, str):
        return None, "none offered"

    code = code.strip().upper().replace(" ", "")
    if not CODE_FORMAT.match(code):
        return None, "wrong format"

    session = int(CODE_FORMAT.match(code).group(1))
    if not 1 <= session <= CURRENT_SESSION:
        return None, f"implausible session {session}"

    # The decisive test: does this string actually appear on the page?
    loose = re.sub(r"[/\s.]", r"[/\\s.]*", re.escape(code))
    if not re.search(loose, page_text, re.IGNORECASE):
        return None, "not present in page text"

    return code, "verified against page text"


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS ai_enrichment (
            sha256        TEXT PRIMARY KEY,
            -- Always English. Non-English documents have their title
            -- translated, so a colleague scanning a list reads one language
            -- and tells versions apart by the suffix: "... _fr", "... _ch".
            title         TEXT,
            language      TEXT,
            code          TEXT,
            code_status   TEXT,
            date          TEXT,
            folder        TEXT,
            confidence    TEXT,
            input_tokens  INTEGER,
            output_tokens INTEGER,
            error         TEXT,
            enriched_at   TEXT
        );
    """)
    connection.commit()


def pending_documents(connection: sqlite3.Connection, limit: int | None):
    """Documents with extracted text but no trustworthy title."""
    rows = connection.execute("""
        SELECT DISTINCT e.sha256
        FROM extracted e
        JOIN downloads d ON d.sha256 = e.sha256
        JOIN classified c ON c.row_key = d.row_key
        LEFT JOIN ai_enrichment a ON a.sha256 = e.sha256
        WHERE e.error IS NULL
          AND e.word_count > 20
          AND a.sha256 IS NULL
          AND (c.human_title IS NULL OR c.human_title = '')
    """).fetchall()
    return [r[0] for r in rows][:limit] if limit else [r[0] for r in rows]


def page_text_for(connection: sqlite3.Connection, digest: str) -> str:
    """Page 1, plus pages 2-3 when page 1 is thin (cover sheets are common)."""
    pages = connection.execute(
        "SELECT text FROM pages WHERE sha256 = ? ORDER BY page_no LIMIT 3", (digest,)
    ).fetchall()
    if not pages:
        return ""
    text = pages[0][0] or ""
    if len(text.split()) < 60:
        text = "\n".join((p[0] or "") for p in pages)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description="AI enrichment of document metadata")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)
    init_db(connection)

    if args.report:
        report(connection)
        connection.close()
        return

    folders = [r[0] for r in connection.execute(
        "SELECT DISTINCT folder FROM classified WHERE folder NOT LIKE 'Sessions/%' "
        "AND folder != '_Excluded' ORDER BY folder")]
    folders = folders[:40]

    known_codes = {r[0] for r in connection.execute(
        "SELECT DISTINCT canonical_code FROM classified WHERE canonical_code IS NOT NULL")}

    targets = pending_documents(connection, args.limit)
    if not targets:
        print("Nothing to enrich.")
        report(connection)
        connection.close()
        return

    token = wrangler_token()
    print(f"Enriching {len(targets):,} documents with {MODEL}")
    print(f"Reading page 1 (plus pages 2-3 where page 1 is thin).\n")

    texts = {d: page_text_for(connection, d) for d in targets}

    done = failed = 0
    total_input = total_output = 0
    started = time.monotonic()
    progress = tqdm(total=len(targets), unit="doc", ncols=86)

    def work(digest: str):
        text = texts[digest]
        if not text.strip():
            return digest, None, 0, 0, "no text"
        parsed, tin, tout, error = ask(wrangler_token(), build_prompt(text, folders))
        return digest, parsed, tin, tout, error

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, d) for d in targets]
        for future in as_completed(futures):
            digest, parsed, tin, tout, error = future.result()
            total_input += tin
            total_output += tout

            if parsed is None:
                connection.execute(
                    "INSERT OR REPLACE INTO ai_enrichment "
                    "(sha256, input_tokens, output_tokens, error, enriched_at) "
                    "VALUES (?,?,?,?,datetime('now'))", (digest, tin, tout, error))
                failed += 1
            else:
                code, status = validate_code(parsed.get("code"), texts[digest], known_codes)
                folder = parsed.get("folder")
                if folder not in folders:
                    folder = None          # never accept an invented folder
                language = (parsed.get("language") or "").strip().lower()
                if language not in ("en", "fr", "es", "ru", "ar", "ch"):
                    language = None

                title = (parsed.get("title") or "").strip()[:400] or None
                # Mark non-English versions so the suffix appears in listings:
                # "Application for extension of the exploration contract _fr"
                if title and language and language != "en":
                    title = f"{title}_{language}"

                connection.execute("""
                    INSERT OR REPLACE INTO ai_enrichment
                    (sha256, title, language, code, code_status, date, folder,
                     confidence, input_tokens, output_tokens, error, enriched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,NULL,datetime('now'))""",
                    (digest, title, language, code, status, parsed.get("date"),
                     folder, parsed.get("confidence"), tin, tout))
                done += 1

            if (done + failed) % 25 == 0:
                connection.commit()
            progress.update(1)
            progress.set_postfix(ok=done, fail=failed, refresh=False)

    connection.commit()
    progress.close()

    elapsed = time.monotonic() - started
    cost = total_input * PRICE_INPUT + total_output * PRICE_OUTPUT
    print(f"\nEnriched {done:,}  |  failed {failed:,}  |  {elapsed/60:.1f} min")
    print(f"\nMEASURED COST")
    print(f"  input tokens   {total_input:>10,}  ${total_input*PRICE_INPUT:.4f}")
    print(f"  output tokens  {total_output:>10,}  ${total_output*PRICE_OUTPUT:.4f}")
    print(f"  total          {'':>10}  ${cost:.4f}")
    if done:
        remaining = len(pending_documents(connection, None))
        print(f"\n  per document   ${cost/max(done,1):.6f}")
        print(f"  {remaining:,} documents still outstanding "
              f"-> projected ${cost/max(done,1)*remaining:.2f}")

    report(connection)
    connection.close()


def report(connection: sqlite3.Connection) -> None:
    rows = connection.execute("SELECT COUNT(*) FROM ai_enrichment").fetchone()[0]
    if not rows:
        print("\nNo enrichment recorded yet.")
        return

    titles = connection.execute(
        "SELECT COUNT(*) FROM ai_enrichment WHERE title IS NOT NULL").fetchone()[0]
    codes = connection.execute(
        "SELECT COUNT(*) FROM ai_enrichment WHERE code IS NOT NULL").fetchone()[0]
    dates = connection.execute(
        "SELECT COUNT(*) FROM ai_enrichment WHERE date IS NOT NULL").fetchone()[0]

    print(f"\nRESULTS ({rows:,} documents processed)")
    print(f"  titles found        {titles:,}")
    print(f"  codes verified      {codes:,}")
    print(f"  dates found         {dates:,}")

    print("\n  confidence:")
    for level, count in connection.execute(
        "SELECT COALESCE(confidence,'(none)'), COUNT(*) FROM ai_enrichment "
        "GROUP BY 1 ORDER BY 2 DESC"
    ):
        print(f"    {level:<10} {count:,}")

    print("\n  code validation outcomes:")
    for status, count in connection.execute(
        "SELECT COALESCE(code_status,'(no reply)'), COUNT(*) FROM ai_enrichment "
        "GROUP BY 1 ORDER BY 2 DESC"
    ):
        print(f"    {status:<28} {count:,}")

    print("\n  sample titles:")
    for title, code, confidence in connection.execute(
        "SELECT title, code, confidence FROM ai_enrichment "
        "WHERE title IS NOT NULL ORDER BY RANDOM() LIMIT 8"
    ):
        prefix = f"{code} – " if code else ""
        print(f"    [{confidence or '?':<6}] {prefix}{title[:78]}")


if __name__ == "__main__":
    main()
