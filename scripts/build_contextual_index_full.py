"""
Build the FULL-CORPUS contextual Vectorize index - "isa-documents-contextual".

Generalizes contextual_retrieval_pilot.py (which only covered session 30) to
every chunk in production D1 (~65,000 rows, all document types: numbered
sessions, ISBA/ST/ internal instructions, technical studies, workshop
material, external/stakeholder submissions, website pages).

ISOLATION, same guarantee as the pilot
---------------------------------------
This touches NOTHING in production:
  - reads FROM the live `chunks` table, writes to NOTHING in D1
  - writes vectors ONLY to a new index ("isa-documents-contextual"), never to
    the live "isa-documents" index
  - progress/checkpointing lives in a local SQLite file
    (data/contextual_full_progress.sqlite), not in D1

Switching production to use this index later is a ONE-LINE wrangler.toml
change (index_name under [[vectorize]]) plus a redeploy - see the commit this
script ships with for the full explanation. Reverting is the same one line,
back to "isa-documents", plus a redeploy. The live index is never modified or
deleted by this script, so that rollback is always available.

Resumable: safe to re-run after any interruption (rate limit, connection
reset, killed process) - already-embedded chunk_ids are tracked in the local
progress DB and skipped on the next run.

Usage:
    python scripts/build_contextual_index_full.py --plan     # dry run, no calls
    python scripts/build_contextual_index_full.py --build    # do it
    python scripts/build_contextual_index_full.py --status   # progress so far
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PROGRESS_DB = ROOT / "data" / "contextual_full_progress.sqlite"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
EMBED_MODEL = "@cf/baai/bge-m3"
DIMENSIONS = 1024
CONTEXTUAL_INDEX = "isa-documents-contextual"

# Same batching discipline as scripts/embed_chunks.py - char-budgeted embed
# batches (bge-m3's real limit is tokens, not passage count; a fixed count
# blew up on dense Chinese/Arabic text before, see that script's own notes),
# larger upsert batches since Vectorize accepts far more per call than the
# embedding endpoint does.
EMBED_BATCH = 20
CHAR_BUDGET = 24_000        # a bit under embed_chunks.py's 30,000: prefixes add length
UPSERT_BATCH = 500
WORKERS = 4

PRICE_PER_TOKEN = 0.012 / 1_000_000
CHARS_TO_TOKENS = 0.27       # measured-ish: ~3.7 chars/token blended multilingual estimate

# A pooled, keep-alive session, not ad-hoc requests.post() calls - see
# d1.py's own docstring: "every request opening a fresh TCP connection
# exhausts Windows' supply of outbound ports over thousands of calls",
# learned the hard way on an earlier upload. This script does thousands of
# calls across 4 parallel workers - the first real run hit exactly that
# failure (a full, silent hang across all workers, no error, no timeout
# firing) because it was using bare requests.post() instead of this.
HTTP = requests.Session()
HTTP.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=WORKERS, pool_maxsize=WORKERS * 2, max_retries=0))

ORGAN_NAMES = {
    "A": "the Assembly", "C": "the Council",
    "LTC": "the Legal and Technical Commission", "FC": "the Finance Committee",
}


def organ_from_code(code: str | None):
    """Returns (organ_code, session_number) or (None, None)."""
    if not code:
        return None, None
    parts = code.split("/")
    if len(parts) >= 3 and parts[1] in ORGAN_NAMES:
        return parts[1], parts[0] if parts[0].isdigit() else None
    if len(parts) >= 3 and parts[2] in ORGAN_NAMES:
        return parts[2], parts[1] if parts[1].isdigit() else None
    return None, None


def session_from_code(code: str | None):
    if not code:
        return None
    m = re.match(r"ISBA/(\d{1,3})/", code)
    return m.group(1) if m else None


def is_internal_st_code(code: str | None) -> bool:
    return bool(code and re.match(r"ISBA/ST/(SGB|AI|IC)/", code))


def document_role(label: str | None, folder: str | None) -> str:
    if folder == "Website":
        return "narrative"
    l = (label or "").lower()
    if re.search(r"\bdecision of the (council|assembly)\b", l):
        return "decision"
    if re.search(
        r"\breport of the secretary-general\b|\bannual report\b|"
        r"\bstatement of the president\b|\bworkshop\b|"
        r"\brecommendations of the legal and technical commission\b", l,
    ):
        return "narrative"
    return "neutral"


def category_for(label: str | None, folder: str | None, tier: str | None) -> str:
    """Python mirror of categoryFor() in src/index.js - kept in sync by hand."""
    if folder == "Website":
        return "ISA website"
    l = (label or "").lower()
    if tier != "secondary":
        if "technical stud" in l:
            return "Technical Study"
        return "ISA official document"
    if "technical stud" in l:
        return "Technical Study"
    if "workshop" in l:
        return "Workshop material"
    if "environmental impact statement" in l or re.search(r"\beis\b", l):
        return "Environmental Impact Statement"
    if "statement of" in l:
        return "Statement"
    return "External / stakeholder source"


def build_prefix(code, label, folder, tier, pubdate) -> str:
    role = document_role(label, folder)
    category = category_for(label, folder, tier)
    title = (label or "").split("–", 1)[-1].strip() or label or code or "an untitled passage"
    date_phrase = f", dated {pubdate}" if pubdate else ""

    if folder == "Website":
        return f'This passage is from the ISA website page "{title}"{date_phrase}.'

    organ_code, session = organ_from_code(code)
    if organ_code and organ_code in ORGAN_NAMES and session:
        organ_phrase = f"of {ORGAN_NAMES[organ_code]} of the International Seabed Authority at its {session}th session"
    elif is_internal_st_code(code):
        organ_phrase = "an internal Secretariat administrative instrument of the International Seabed Authority"
    else:
        organ_phrase = "of the International Seabed Authority"

    role_phrase = {"decision": "a decision", "narrative": "a narrative or reporting document",
                   "neutral": "a document"}[role]
    identity = f"{code} (“{title}”)" if code else f'"{title}"'
    return f"This passage is from {identity}, {role_phrase} ({category}) {organ_phrase}{date_phrase}."


# --------------------------------------------------------------- API calls

def embed(texts: list[str], _attempt: int = 0):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    try:
        r = HTTP.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                           json={"text": texts}, timeout=60)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 4:
            raise
        time.sleep(2 ** _attempt)
        return embed(texts, _attempt=_attempt + 1)
    if r.status_code in (401, 403) and _attempt == 0:
        d1.refresh_token()
        return embed(texts, _attempt=1)
    if r.status_code != 200:
        raise RuntimeError(f"embed HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["result"]["data"]


def upsert_vectors(vectors: list[dict], _attempt: int = 0):
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{CONTEXTUAL_INDEX}/upsert")
    body = "\n".join(json.dumps(v) for v in vectors)
    try:
        r = HTTP.post(url, headers={"Authorization": f"Bearer {d1.token()}",
                                          "Content-Type": "application/x-ndjson"},
                           data=body.encode("utf-8"), timeout=60)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 4:
            raise
        time.sleep(2 ** _attempt)
        return upsert_vectors(vectors, _attempt=_attempt + 1)
    if r.status_code not in (200, 201, 202):
        raise RuntimeError(f"upsert HTTP {r.status_code}: {r.text[:200]}")


# --------------------------------------------------------------- data / progress

def init_progress_db() -> sqlite3.Connection:
    PROGRESS_DB.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(PROGRESS_DB, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS progress (
            chunk_id TEXT PRIMARY KEY, embedded INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def fetch_all_chunks() -> list[dict]:
    """Paged - D1's query() returns everything in one shot for this table size
    (~65k rows), but page defensively in case the API caps a single response."""
    all_rows: list[dict] = []
    last_id = ""
    PAGE = 5000
    while True:
        result = d1.query(
            "SELECT chunk_id, doc, code, label, folder, tier, pubdate, page, text "
            "FROM chunks WHERE chunk_id > ? ORDER BY chunk_id LIMIT ?",
            [last_id, PAGE])
        if not result.get("success"):
            raise RuntimeError(f"D1 query failed: {result.get('errors')}")
        rows = result["result"][0]["results"]
        if not rows:
            break
        all_rows.extend(rows)
        last_id = rows[-1]["chunk_id"]
        if len(rows) < PAGE:
            break
    return all_rows


def do_plan() -> None:
    rows = fetch_all_chunks()
    print(f"{len(rows):,} total chunks in production D1")
    total_chars = sum(len(r["text"] or "") for r in rows)
    prefix_chars = sum(len(build_prefix(r["code"], r["label"], r["folder"], r["tier"], r["pubdate"]))
                        for r in rows[:2000])  # sample for speed
    avg_prefix = prefix_chars / min(2000, len(rows))
    total_chars_with_prefix = total_chars + avg_prefix * len(rows)
    tokens = total_chars_with_prefix * CHARS_TO_TOKENS
    cost = tokens * PRICE_PER_TOKEN
    print(f"~{total_chars_with_prefix/1e6:.1f}M characters incl. contextual prefixes")
    print(f"~{tokens/1e6:.1f}M tokens estimated -> ~${cost:.2f} at bge-m3 pricing")
    n_batches = len(rows) / EMBED_BATCH
    print(f"~{n_batches:,.0f} embed batches of ~{EMBED_BATCH} chunks, {WORKERS} parallel workers")


def do_status() -> None:
    if not PROGRESS_DB.exists():
        print("No progress DB yet - nothing built.")
        return
    conn = init_progress_db()
    done = conn.execute("SELECT COUNT(*) FROM progress WHERE embedded = 1").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM progress").fetchone()[0]
    conn.close()
    print(f"{done:,} / {total:,} chunks embedded into '{CONTEXTUAL_INDEX}'")


def do_build() -> None:
    print("Fetching all chunks from production D1 (read-only)...")
    rows = fetch_all_chunks()
    print(f"{len(rows):,} chunks total")

    conn = init_progress_db()
    known = {r[0] for r in conn.execute("SELECT chunk_id FROM progress").fetchall()}
    new_rows = [r for r in rows if r["chunk_id"] not in known]
    if new_rows:
        conn.executemany("INSERT OR IGNORE INTO progress (chunk_id, embedded) VALUES (?, 0)",
                          [(r["chunk_id"],) for r in new_rows])
        conn.commit()

    pending_ids = {r[0] for r in conn.execute(
        "SELECT chunk_id FROM progress WHERE embedded = 0").fetchall()}
    conn.close()
    pending = [r for r in rows if r["chunk_id"] in pending_ids]
    print(f"{len(pending):,} chunks still need embedding+upsert "
          f"({len(rows) - len(pending):,} already done in a prior run)")
    if not pending:
        print("Nothing to do.")
        return

    d1.refresh_token()

    # Build char-budgeted batches, same discipline as embed_chunks.py.
    batches: list[list[dict]] = []
    current: list[dict] = []
    current_chars = 0
    for r in pending:
        prefix = build_prefix(r["code"], r["label"], r["folder"], r["tier"], r["pubdate"])
        r["_prefixed_text"] = f"{prefix} {r['text']}"
        size = len(r["_prefixed_text"])
        if current and (len(current) >= EMBED_BATCH or current_chars + size > CHAR_BUDGET):
            batches.append(current)
            current, current_chars = [], 0
        current.append(r)
        current_chars += size
    if current:
        batches.append(current)

    print(f"{len(batches):,} embed batches, {WORKERS} parallel workers\n")

    # RLock, not Lock: flush_upsert() re-acquires this same lock while its
    # caller (below) is still holding it - a plain Lock deadlocks the first
    # time pending_upsert reaches UPSERT_BATCH, which is exactly what
    # happened on the real run (hung permanently at the same chunk count
    # twice in a row, no error, no timeout - the signature of a deadlock,
    # not a network fault).
    write_lock = threading.RLock()
    progress_conn = init_progress_db()
    done_count = [0]
    pbar = tqdm(total=len(pending), unit="chunk", ncols=84)

    def work(batch: list[dict]):
        texts = [r["_prefixed_text"] for r in batch]
        try:
            vectors_data = embed(texts)
        except Exception as e:  # noqa: BLE001
            return batch, None, str(e)[:200]
        vectors = [
            {"id": r["chunk_id"], "values": vec,
             "metadata": {"code": r["code"] or "", "label": (r["label"] or "")[:200]}}
            for r, vec in zip(batch, vectors_data)
        ]
        return batch, vectors, None

    pending_upsert: list[dict] = []
    pending_upsert_ids: list[str] = []
    failed = 0
    seen_errors: set[str] = set()

    def flush_upsert():
        nonlocal pending_upsert, pending_upsert_ids, failed
        if not pending_upsert:
            return
        try:
            upsert_vectors(pending_upsert)
        except Exception as e:  # noqa: BLE001
            msg = str(e)[:200]
            if msg not in seen_errors:
                seen_errors.add(msg)
                tqdm.write(f"  upsert failed: {msg}")
            failed += len(pending_upsert)
            pending_upsert, pending_upsert_ids = [], []
            return
        with write_lock:
            progress_conn.executemany(
                "UPDATE progress SET embedded = 1 WHERE chunk_id = ?",
                [(cid,) for cid in pending_upsert_ids])
            progress_conn.commit()
        pending_upsert, pending_upsert_ids = [], []

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, b) for b in batches]
        for fut in as_completed(futures):
            batch, vectors, error = fut.result()
            if error:
                if error not in seen_errors:
                    seen_errors.add(error)
                    tqdm.write(f"  embed failed: {error}")
                failed += len(batch)
                pbar.update(len(batch))
                continue
            with write_lock:
                pending_upsert.extend(vectors)
                pending_upsert_ids.extend(r["chunk_id"] for r in batch)
                if len(pending_upsert) >= UPSERT_BATCH:
                    flush_upsert()
            pbar.update(len(batch))
            done_count[0] += len(batch)

    flush_upsert()
    pbar.close()
    progress_conn.close()
    print(f"\ndone: {done_count[0]:,} embedded, {failed:,} failed "
          f"(re-run --build to retry failures)")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if args.plan:
        do_plan()
    elif args.status:
        do_status()
    elif args.build:
        do_build()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
