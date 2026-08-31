"""
Upload chatbot-eligible passages to D1, with keyword search enabled.

WHY D1 AS WELL AS VECTORIZE
---------------------------
Vectorize returns identifiers and similarity scores, not text. The chatbot needs
the actual words twice over: to give the model something to read, and to quote a
verbatim excerpt in each citation so a colleague can check the answer.

D1 also provides keyword search (FTS5), which catches what semantic search
misses — an exact document code, a contractor's name, a specific figure. The
Worker runs both and merges the results.

Only Sessions/ passages are uploaded: that is the agreed chatbot scope.

Usage:
    python scripts/upload_chunks_to_d1.py --schema     # create tables
    python scripts/upload_chunks_to_d1.py              # upload
    python scripts/upload_chunks_to_d1.py --status
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import requests
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
DATABASE_ID = "17d79331-c153-42e5-8cc1-acd86887c34d"
# D1 rejects statements over roughly 100 KB (SQLITE_TOOBIG). Passages run to
# 3,000 characters, so batches are sized by total CHARACTERS rather than row
# count — 120 rows was fine for short passages and far too large for long ones.
#
# Escaping doubles every apostrophe, and the INSERT wrapper adds its own
# overhead, so the SQL sent is materially larger than the text it carries.
# 60,000 characters of passage still produced statements over D1's limit.
BATCH = 12
CHAR_BUDGET = 18_000

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

SCHEMA = [
    "DROP TABLE IF EXISTS chunks",
    "DROP TABLE IF EXISTS chunks_fts",
    """CREATE TABLE chunks (
         chunk_id  TEXT PRIMARY KEY,
         doc       TEXT NOT NULL,
         page      INTEGER NOT NULL,
         label     TEXT,
         code      TEXT,
         folder    TEXT,
         language  TEXT,
         pubdate   TEXT,
         text      TEXT NOT NULL
       )""",
    "CREATE INDEX idx_chunks_doc ON chunks(doc)",
    "CREATE INDEX idx_chunks_code ON chunks(code)",
    # FTS5 gives keyword search alongside Vectorize's semantic search.
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, text)",
]


def token() -> str:
    subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
                   capture_output=True, timeout=120, check=False)
    for path in CONFIG_PATHS:
        try:
            m = re.search(r'oauth_token\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
            if m:
                return m.group(1)
        except OSError:
            continue
    sys.exit("No wrangler token. Run: npx.cmd wrangler login")


# One pooled, keep-alive connection for the whole run.
#
# Opening a fresh TCP connection per request exhausts Windows' supply of
# outbound ports over thousands of calls, after which connections are refused.
# That is why uploads ran cleanly for a few hundred rows and then failed at a
# rising rate — 21,827 failures against 8,121 successes — while any single
# request tested in isolation succeeded.
_TOKEN: str | None = None

SESSION = requests.Session()
SESSION.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=4, pool_maxsize=4, max_retries=0))


def d1(sql: str, params: list | None = None, tok: str | None = None) -> dict:
    """
    Run a statement against D1, retrying transient network faults.

    An upload of 90,000 rows takes hours, and a single dropped connection
    should not end it — the first attempt died at 12,547 with a connection
    reset.
    """
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/d1/database/{DATABASE_ID}/query")
    for attempt in range(4):
        try:
            response = SESSION.post(
                url, headers={"Authorization": f"Bearer {tok}",
                              "Connection": "keep-alive"},
                json={"sql": sql, "params": params or []}, timeout=180)
            if response.status_code >= 500:
                raise requests.ConnectionError(f"HTTP {response.status_code}")

            payload = response.json()
            # Wrangler's OAuth token lasts about an hour, and this run takes
            # longer than that. Renew and retry rather than failing every
            # remaining batch — 7,503 rows were lost to this before it was
            # handled here, though the other scripts already did.
            errors = str(payload.get("errors", ""))
            if not payload.get("success") and (
                    "Authentication" in errors or "not authorized" in errors):
                global _TOKEN
                _TOKEN = token()
                tok = _TOKEN
                continue

            return payload
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 3:
                return {"success": False, "errors": [{"message": "connection failed"}]}
            time.sleep(2 ** attempt)
    return {"success": False, "errors": [{"message": "unreachable"}]}


import re as _re
_CONTROL_CHARS = _re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    # NULL bytes and other control characters are a broken-font-encoding
    # artifact - the same root cause already documented for "(cid:0)(cid:0)..."
    # runs from pdfplumber. 43 passages failed upload with "unrecognized
    # token" errors that traced to an embedded \x00 breaking D1's SQL parser
    # mid-string, since this script builds raw SQL text rather than binding
    # parameters. Stripped here rather than left in: a control character has
    # no legitimate place in searchable prose, and \n/\t/\r are kept.
    text = _CONTROL_CHARS.sub("", text)
    return "'" + text.replace("'", "''") + "'"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--schema", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    tok = token()

    if args.schema:
        for statement in SCHEMA:
            result = d1(statement, tok=tok)
            ok = result.get("success")
            print(f"  {'ok  ' if ok else 'FAIL'} {statement.split(chr(10))[0][:60]}")
            if not ok:
                print("      ", str(result.get("errors"))[:160])
        return

    if args.status:
        result = d1("SELECT COUNT(*) AS n FROM chunks", tok=tok)
        try:
            n = result["result"][0]["results"][0]["n"]
            print(f"passages in D1: {n:,}")
        except Exception:
            print("could not read count:", str(result)[:200])
        return

    local = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = local.execute("""
        SELECT ch.chunk_id, ch.sha256, ch.page_no, ch.text,
               cl.display_label, cl.canonical_code, cl.folder,
               cl.language, cl.publication_date
        FROM chunks ch
        JOIN downloads d  ON d.sha256 = ch.sha256
        JOIN classified cl ON cl.row_key = d.row_key
        WHERE cl.chatbot_eligible = 1
        GROUP BY ch.chunk_id
    """).fetchall()
    # The read connection must be closed before opening a writer: SQLite holds
    # a lock for the life of the SELECT, and writing while it is open fails with
    # "database is locked". rows is already materialised, so nothing is lost.
    local.close()

    # Resume: skip anything already sent. Tracked locally rather than by
    # querying D1, which would mean fetching 90,000 ids over the network.
    local_write = sqlite3.connect(DB, timeout=30)
    local_write.execute(
        "CREATE TABLE IF NOT EXISTS d1_sent (chunk_id TEXT PRIMARY KEY)")
    local_write.commit()
    already = {r[0] for r in local_write.execute("SELECT chunk_id FROM d1_sent")}
    if already:
        rows = [r for r in rows if r[0] not in already]
        print(f"resuming — {len(already):,} already uploaded")

    if args.limit:
        rows = rows[:args.limit]

    print(f"Uploading {len(rows):,} passages to D1 (Sessions only)\n")

    sent = failed = 0
    seen_errors: set[str] = set()
    progress = tqdm(total=len(rows), unit="row", ncols=84)

    batches: list[list] = []
    current: list = []
    used = 0
    for row in rows:
        size = len(row[3] or "") + 200
        if current and (len(current) >= BATCH or used + size > CHAR_BUDGET):
            batches.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        batches.append(current)

    # A work queue, not a for-loop over `batches`. An oversized batch is split
    # and the halves pushed back on; mutating a list while iterating it made
    # index() match the wrong element and reprocess batches endlessly — 41,621
    # spurious failures against 6,154 real successes.
    queue = list(reversed(batches))
    while queue:
        batch = queue.pop()
        values = ",".join(
            "(" + ",".join(escape(v) for v in (
                r[0], r[1], r[2], r[4], r[5], r[6], r[7], r[8], r[3][:3000])) + ")"
            for r in batch)
        result = d1(
            "INSERT OR REPLACE INTO chunks "
            "(chunk_id, doc, page, label, code, folder, language, pubdate, text) "
            f"VALUES {values}", tok=tok)

        # A batch that is still too long is split and retried rather than lost.
        if not result.get("success") and len(batch) > 1 and \
                "TOOBIG" in str(result.get("errors", "")):
            half = len(batch) // 2
            queue.append(batch[half:])
            queue.append(batch[:half])
            continue          # no progress tick: these rows are retried, not done

        if result.get("success"):
            fts = ",".join(
                "(" + escape(r[0]) + "," + escape(r[3][:3000]) + ")" for r in batch)
            # DELETE first: chunks_fts is a virtual table with no key, so this
            # insert APPENDS where the `chunks` insert above REPLACES. Repeated
            # uploads left 15,770 duplicate index rows, and fuse() in the Worker
            # adds a rank score PER OCCURRENCE, so duplicates quietly outranked
            # better matches. See scripts/clean_fts_index.py.
            ids = ",".join(escape(r[0]) for r in batch)
            d1(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ids})", tok=tok)
            d1(f"INSERT INTO chunks_fts (chunk_id, text) VALUES {fts}", tok=tok)
            local_write.executemany(
                "INSERT OR IGNORE INTO d1_sent (chunk_id) VALUES (?)",
                [(r[0],) for r in batch])
            local_write.commit()
            sent += len(batch)
        else:
            failed += len(batch)
            # Report every distinct error once. Capping this by failure COUNT
            # meant a run that failed 21,827 times printed nothing after the
            # first two dozen, leaving no way to see what was wrong.
            message = str(result.get("errors"))[:140]
            if message not in seen_errors:
                seen_errors.add(message)
                tqdm.write(f"  failed: {message}")

        progress.update(len(batch))
        progress.set_postfix(ok=sent, fail=failed, refresh=False)

    progress.close()
    print(f"\nUploaded {sent:,}  |  failed {failed:,}")
    local_write.close()


if __name__ == "__main__":
    main()
