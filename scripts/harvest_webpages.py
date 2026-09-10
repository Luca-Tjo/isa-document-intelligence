"""
Harvest isa.org.jm's own content pages (not documents) into the chatbot corpus.

WHY THIS EXISTS
---------------
Real feedback, repeatedly: the chatbot's answer was stale or thin next to what
the live website already shows — a REMP's status had moved on since the last
document ingested about it, a programme page (the SHE mentoring programme) had
detail no session document restates. The site's own ~380 informational pages
(status trackers, programme pages, organ pages — NOT the PDF documents, which
already have their own pipeline) were never part of the corpus at all.

SUPPLEMENT, NOT REPLACE
-----------------------
Luca's explicit call: these pages should fill gaps and give current status,
never outrank or replace the Authority's own documents when a document
addresses the same point. Deliberately NOT a new tier value — tier is left
at its D1 default ('primary'), because this genuinely IS ISA's own official
content, same standing as any other Authority document. What actually keeps
it from outranking a real document on the same point: src/index.js's
documentRole() classifies anything with folder='Website' as "narrative" —
a status/programme page always DESCRIBES something rather than BEING the
decision itself, the same bucket an Annual Report already falls into, with
the same already-approved behaviour (cited freely, but a real decision
document leads when both address the same point). This script's job is
only to get the text in, tagged folder='Website'; the preference lives
entirely in the Worker.

SOURCE
------
The WordPress page-sitemap.xml lists ~383 URLs (checked live: 383 as of
2026-09). This is DELIBERATELY the page-sitemap only, not post-sitemap (news
articles — a different, much larger and more time-sensitive corpus, out of
scope here) or attachment-sitemap (the PDFs — already covered).

NO NEW DEPENDENCY
-----------------
Only `requests` is installed in this environment; no bs4/lxml. Uses stdlib
html.parser instead of adding one, matching every other script's minimal
footprint.

CITATIONS
---------
A web-sourced chunk has no PDF in R2 to link to. `doc` here is sha256(URL) —
just a grouping key, not a file hash — but `code`, which real documents use
for their ISBA code and which these pages have no equivalent of, holds the
actual live URL instead of being left null. The client recognises a
URL-shaped `code` and links the citation straight to it rather than
/doc/{sha}. See the corresponding src/index.js change.

Usage:
    python scripts/harvest_webpages.py --pilot          # a handful of named pages, prints only, writes nothing
    python scripts/harvest_webpages.py --limit 20        # first 20 sitemap URLs, prints only
    python scripts/harvest_webpages.py --apply           # the real run: embeds + writes to D1 and Vectorize
    python scripts/harvest_webpages.py --status
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
DATABASE_ID = "17d79331-c153-42e5-8cc1-acd86887c34d"
# Production switched to the contextual index on 2026-09-09 (see
# build_contextual_index_full.py) - this MUST track whatever env.VECTORIZE
# in wrangler.toml actually points at, or newly-harvested pages become
# invisible to the live chatbot while still looking like they succeeded.
INDEX = "isa-documents-contextual"
EMBED_MODEL = "@cf/baai/bge-m3"
DIMENSIONS = 1024

HTTP = requests.Session()
HTTP.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=2, pool_maxsize=4, max_retries=0))

SITEMAP_URL = "https://www.isa.org.jm/page-sitemap.xml"
FOLDER_MARK = "Website"          # how these rows are recognised/audited/removable later

WORDS_PER_CHUNK = 350
OVERLAP_WORDS = 35
MIN_CHUNK_WORDS = 20
MAX_CHUNK_CHARS = 3000

# A handful of the exact pages real feedback named, for a fast, cheap pilot
# before committing to the full 383-page crawl.
PILOT_URLS = [
    "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/other-regions/",
    "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/",
    "https://isa.org.jm/isa-partnership-fund/",
    "https://isa.org.jm/capacity-development-training-and-technical-assistance/widsr-project/see-her-exceed/",
    "https://isa.org.jm/protection-of-the-marine-environment/environment-thresholds/",
]

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

SKIP_TAGS = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form", "aside"}


class PageTextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text: title + body text, nav/header/footer/script stripped."""

    def __init__(self):
        super().__init__()
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []
        self.in_title = False
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag in SKIP_TAGS:
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth:
            return
        text = data.strip()
        if not text:
            return
        if self.in_title:
            self.title_parts.append(text)
        else:
            self.body_parts.append(text)

    @property
    def title(self) -> str:
        # WordPress titles usually read "Page Name - International Seabed Authority".
        raw = " ".join(self.title_parts).strip()
        return re.sub(r"\s*[-|]\s*International Seabed Authority.*$", "", raw).strip()

    @property
    def text(self) -> str:
        joined = " ".join(self.body_parts)
        joined = re.sub(r"\s+", " ", joined)
        return joined.strip()


def clean_words(text: str) -> list[str]:
    return text.split()


def chunk_text(text: str) -> list[str]:
    """Same shape as build_chunks.py's chunk_pages(), for one page (no page numbers)."""
    words = clean_words(text)
    if len(words) < MIN_CHUNK_WORDS:
        return []

    chunks = []
    position = 0
    step = WORDS_PER_CHUNK - OVERLAP_WORDS

    while position < len(words):
        window = words[position:position + WORDS_PER_CHUNK]
        consumed, length = 0, 0
        for word in window:
            extra = len(word) + 1
            if length + extra > MAX_CHUNK_CHARS and consumed > 0:
                break
            length += extra
            consumed += 1
        used = window[:consumed]
        chunk = " ".join(used)
        if len(used) >= MIN_CHUNK_WORDS or not chunks:
            chunks.append(chunk)
        advance = max(consumed - OVERLAP_WORDS, 1) if consumed < len(window) else step
        position += advance

    return chunks


def fetch_sitemap_urls() -> list[tuple[str, str | None]]:
    """Returns [(url, lastmod)]. English-only pages: sitemap slugs for other
    languages use non-ASCII characters (Cyrillic, Arabic) in the URL itself,
    an easy and reliable filter without fetching the page first."""
    resp = requests.get(SITEMAP_URL, timeout=30)
    resp.raise_for_status()
    entries = re.findall(
        r"<loc><!\[CDATA\[([^\]]+)\]\]></loc>\s*(?:<lastmod><!\[CDATA\[([^\]]+)\]\]></lastmod>)?",
        resp.text,
    )
    out = []
    for url, lastmod in entries:
        if not url.isascii():
            continue
        out.append((url, lastmod or None))
    return out


def fetch_page(url: str) -> tuple[str, str] | None:
    """Returns (title, text) or None if the page had too little to say."""
    try:
        resp = requests.get(url, timeout=30, headers={"User-Agent": "isa-docs-internal-tool/1.0"})
        resp.raise_for_status()
    except Exception as error:  # noqa: BLE001
        print(f"  fetch failed: {url} — {str(error)[:120]}")
        return None

    # requests guesses encoding from HTTP headers when the server omits a
    # charset; WordPress sites are near-universally UTF-8 regardless of what
    # the header says (or doesn't say) — forcing it fixed titles rendering
    # with a replacement character for en-dashes etc.
    resp.encoding = "utf-8"

    parser = PageTextExtractor()
    parser.feed(resp.text)
    title = parser.title or url
    text = strip_boilerplate(parser.text)
    if len(text.split()) < MIN_CHUNK_WORDS:
        return None
    return title, text


# WordPress accessibility/UI furniture that has nothing to do with page
# content — "Skip to content" (a11y skip-link), "Close" (menu/cookie-banner
# button) — seen leaking into every single pilot page's extracted text.
BOILERPLATE_PREFIX = re.compile(r"^(Close\s+)?(Skip to content\s+)?", re.IGNORECASE)


def strip_boilerplate(text: str) -> str:
    return BOILERPLATE_PREFIX.sub("", text, count=1).strip()


def token() -> str:
    subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
                    capture_output=True, timeout=120, check=False)
    for path in CONFIG_PATHS:
        try:
            match = re.search(r'oauth_token\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
            if match:
                return match.group(1)
        except OSError:
            continue
    sys.exit("No wrangler token. Run: npx.cmd wrangler login")


def embed(texts: list[str]) -> list[list[float]] | None:
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    resp = HTTP.post(url, headers={"Authorization": f"Bearer {token()}"},
                      json={"text": texts}, timeout=60)
    if resp.status_code != 200:
        print(f"  embed failed: HTTP {resp.status_code}: {resp.text[:200]}")
        return None
    data = (resp.json().get("result") or {}).get("data")
    if not data or len(data) != len(texts):
        print(f"  embed failed: unexpected shape")
        return None
    return data


def vectorize_upsert(vectors: list[dict]) -> bool:
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{INDEX}/upsert")
    ndjson = "\n".join(json.dumps(v) for v in vectors)
    resp = HTTP.post(url, headers={"Authorization": f"Bearer {token()}",
                                    "Content-Type": "application/x-ndjson"},
                      data=ndjson, timeout=60)
    if resp.status_code != 200:
        print(f"  vectorize upsert failed: HTTP {resp.status_code}: {resp.text[:200]}")
        return False
    return True


def d1_execute(sql: str, params: list | None = None, _retried: bool = False) -> dict | None:
    """
    Real run turned up two distinct failures this hits: a 401 (wrangler's
    OAuth token expired mid-run — retried once with a fresh token, same
    pattern embed() already used), and "too many SQL variables" on a large
    page's batched INSERT (D1's per-statement variable limit is lower than
    plain SQLite's — see the caller, which now sub-batches instead of one
    INSERT per page regardless of size). Both silently orphaned a page's
    Vectorize upsert (which runs BEFORE this) with no matching D1 row,
    caught only by checking the real output log line by line after the
    "successful" run finished — a page can look processed and still be
    incomplete. Worth remembering for anything else built the same way.
    """
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/d1/database/{DATABASE_ID}/query"
    body = {"sql": sql}
    if params is not None:
        body["params"] = params
    resp = requests.post(url, headers={"Authorization": f"Bearer {token()}"}, json=body, timeout=60)
    if resp.status_code in (401, 403) and not _retried:
        return d1_execute(sql, params, _retried=True)  # token() re-runs `wrangler whoami` each call
    if resp.status_code != 200:
        print(f"  D1 query failed: HTTP {resp.status_code}: {resp.text[:200]}")
        return None
    return resp.json()


def process_page(url: str, lastmod: str | None, apply: bool) -> int:
    fetched = fetch_page(url)
    if not fetched:
        print(f"  skip (too little text): {url}")
        return 0
    title, text = fetched
    chunks = chunk_text(text)
    if not chunks:
        print(f"  skip (chunking produced nothing): {url}")
        return 0

    doc_sha = hashlib.sha256(url.encode()).hexdigest()
    pubdate = (lastmod or "")[:10] or None

    print(f"  {title!r} — {len(chunks)} chunk(s), {len(text.split())} words")
    if not apply:
        print(f"    preview: {chunks[0][:220]}...")
        return len(chunks)

    # Contextual prefix (see embed_chunks.py's writeup) - website pages are
    # always folder="Website", so this mirrors documentRole()'s "narrative"
    # website branch directly rather than the fuller organ/session logic
    # that only applies to numbered ISA documents.
    date_phrase = f", dated {pubdate}" if pubdate else ""
    prefix = f'This passage is from the ISA website page "{title}"{date_phrase}.'
    prefixed_chunks = [f"{prefix} {c}" for c in chunks]

    vectors = embed(prefixed_chunks)
    if not vectors:
        return 0

    vec_payload = []
    d1_rows = []
    for i, (chunk_text_, vector) in enumerate(zip(chunks, vectors)):
        chunk_id = f"{doc_sha[:20]}:{i}"
        vec_payload.append({
            "id": chunk_id,
            "values": vector,
            "metadata": {"doc": doc_sha, "page": 1},
        })
        # `code` holds the live URL, not an ISBA code — these pages have no
        # such code, and leaving it null would waste the one field that lets
        # a citation link back to a real place. citationsFor() in
        # src/index.js reads it the same way as any other citation code, but
        # renderCitation() on the client recognises a URL-shaped code (or
        # folder='Website') and links straight to it instead of /doc/{sha},
        # since there is no R2 PDF behind a website page.
        d1_rows.append((chunk_id, doc_sha, 1, title, url, FOLDER_MARK, "en", pubdate, chunk_text_))

    if not vectorize_upsert(vec_payload):
        return 0

    # tier is left at its D1 default ('primary') deliberately — this IS
    # ISA's own official content, the same standing as any other Authority
    # document. What keeps it from outranking a real document on the same
    # point is documentRole() classifying anything folder='Website' as
    # "narrative" (a status page describes, it doesn't decide) — the exact
    # same mechanism an Annual Report already gets, not a new one.
    #
    # D1_ROW_BATCH caps each INSERT at a small row count regardless of how
    # many chunks one page produced — a real 15-chunk page ("Member
    # States") hit "too many SQL variables" doing all of them in one
    # statement. D1's actual per-statement variable ceiling is lower than
    # plain SQLite's default of 999; an 11-chunk page (99 variables at 9
    # columns/row) succeeded elsewhere in the same run, so 8 rows/statement
    # (72 variables) is a safely conservative batch size, not a guess.
    D1_ROW_BATCH = 8
    for start in range(0, len(d1_rows), D1_ROW_BATCH):
        batch = d1_rows[start:start + D1_ROW_BATCH]
        placeholders = ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(batch))
        flat = [v for row in batch for v in row]
        result = d1_execute(
            f"INSERT OR REPLACE INTO chunks (chunk_id, doc, page, label, code, folder, language, pubdate, text) "
            f"VALUES {placeholders}",
            flat,
        )
        if result is None:
            return 0

        # chunks_fts_contextual (not chunks_fts) and the contextual prefix on
        # the indexed text - keyword search switched to the contextual table
        # on 2026-09-09, same as semantic search. The stored `chunks.text`
        # above stays unprefixed; only the search copy carries the prefix.
        fts_placeholders = ",".join(["(?,?)"] * len(batch))
        fts_flat = [v for chunk_id, _, _, _, _, _, _, _, chunk_text_ in batch
                    for v in (chunk_id, f"{prefix} {chunk_text_}")]
        if d1_execute(f"INSERT OR REPLACE INTO chunks_fts_contextual (chunk_id, text) VALUES {fts_placeholders}", fts_flat) is None:
            return 0

    return len(chunks)


def already_harvested() -> set[str]:
    """sha256(url) for every page already written — a long run over a real
    network WILL get interrupted (confirmed: a multi-day host sleep mid-run
    corrupted a subprocess timeout deadline and killed the process at page
    111/381). Re-running should pick up where it left off, not re-fetch,
    re-embed, and re-write 111 pages for nothing."""
    result = d1_execute("SELECT DISTINCT doc FROM chunks WHERE folder = ?", [FOLDER_MARK])
    if not result:
        return set()
    return {row["doc"] for row in result["result"][0]["results"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Harvest isa.org.jm content pages")
    parser.add_argument("--pilot", action="store_true", help="A handful of named pages, prints only")
    parser.add_argument("--limit", type=int, help="First N sitemap URLs, prints only unless --apply")
    parser.add_argument("--apply", action="store_true", help="Actually embed and write to D1/Vectorize")
    parser.add_argument("--status", action="store_true", help="Count website-sourced chunks already in D1")
    parser.add_argument("--yes", action="store_true",
                        help="Skip the interactive confirmation (for weekly_update.py / scheduled runs)")
    args = parser.parse_args()

    if args.status:
        result = d1_execute("SELECT COUNT(*) as n, COUNT(DISTINCT doc) as docs FROM chunks WHERE folder = ?",
                             [FOLDER_MARK])
        if result:
            row = result["result"][0]["results"][0]
            print(f"Website-sourced chunks in D1: {row['n']:,} across {row['docs']:,} pages")
        return

    if args.pilot:
        urls = [(u, None) for u in PILOT_URLS]
    else:
        print("Fetching sitemap...")
        urls = fetch_sitemap_urls()
        print(f"{len(urls)} English-language pages found in sitemap")
        if args.limit:
            urls = urls[:args.limit]

    if args.apply:
        done = already_harvested()
        if done:
            before = len(urls)
            urls = [(u, lm) for u, lm in urls if hashlib.sha256(u.encode()).hexdigest() not in done]
            print(f"Resuming: {before - len(urls)} pages already harvested, {len(urls)} remaining")

    if args.apply and not args.pilot and not args.limit and not args.yes:
        if not urls:
            print("Nothing new to harvest.")
            return
        confirm = input(f"About to embed and write {len(urls)} pages to PRODUCTION D1/Vectorize. Type 'yes' to continue: ")
        if confirm.strip().lower() != "yes":
            print("Aborted.")
            return
    if args.yes and not urls:
        print("Nothing new to harvest.")
        return

    total_chunks = 0
    for i, (url, lastmod) in enumerate(urls, 1):
        print(f"[{i}/{len(urls)}] {url}")
        try:
            total_chunks += process_page(url, lastmod, apply=args.apply)
        except Exception as error:  # noqa: BLE001
            # One page's failure — a token hiccup, a transient network error,
            # a malformed page — must not take down a 380-page run. Print
            # and move on; a re-run picks up anything skipped this way via
            # already_harvested() above.
            print(f"  FAILED, skipping: {str(error)[:160]}")
        if args.apply:
            time.sleep(0.3)  # polite delay against ISA's own server

    print(f"\n{'Wrote' if args.apply else 'Would write'} {total_chunks} chunks from {len(urls)} pages")


if __name__ == "__main__":
    main()
