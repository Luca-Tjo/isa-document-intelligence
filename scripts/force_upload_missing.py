"""
One-off: force-upload the chunk_ids in data/d1_missing.txt, bypassing
upload_chunks_to_d1.py's normal resume check.

WHY THIS WAS NEEDED
--------------------
d1_sent (local bookkeeping of "successfully sent at some point") had drifted
from what is actually live in D1 - some chunks were sent once, then later
purged (the citation-code fix, or an earlier partial run), and d1_sent was
never corrected to reflect that. The normal upload script trusts d1_sent and
saw nothing to do. This reads the exact chunk_ids confirmed missing by
comparing D1's live content directly (not local bookkeeping) against the
document-level target, and inserts exactly those.
"""
import re
import sqlite3
import sys
import time
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
MISSING = ROOT / "data" / "d1_missing.txt"

CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = CONTROL_CHARS.sub("", str(value))
    return "'" + text.replace("'", "''") + "'"


def main() -> None:
    ids = [line.strip() for line in MISSING.read_text(encoding="utf-8").splitlines()
          if line.strip()]
    print(f"{len(ids):,} chunk_ids to force-upload")

    connection = sqlite3.connect(str(DB), timeout=30)
    placeholders = ",".join("?" * len(ids))
    rows = connection.execute(f"""
        SELECT ch.chunk_id, ch.sha256, ch.page_no, cl.display_label,
               cl.canonical_code, cl.folder, cl.language, cl.publication_date, ch.text
        FROM chunks ch
        JOIN downloads d  ON d.sha256 = ch.sha256
        JOIN classified cl ON cl.row_key = d.row_key
        WHERE ch.chunk_id IN ({placeholders})
        GROUP BY ch.chunk_id
    """, ids).fetchall()
    connection.close()
    print(f"resolved {len(rows):,} of {len(ids):,} to full rows")

    d1.refresh_token()
    sent = failed = 0
    seen_errors = set()
    progress = tqdm(total=len(rows), unit="row", ncols=84)

    BATCH, CHAR_BUDGET = 12, 18_000
    batches, current, used = [], [], 0
    for row in rows:
        size = len(row[8] or "") + 200
        if current and (len(current) >= BATCH or used + size > CHAR_BUDGET):
            batches.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        batches.append(current)

    queue = list(reversed(batches))
    while queue:
        batch = queue.pop()
        values = ",".join(
            "(" + ",".join(escape(v) for v in (
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8][:3000])) + ")"
            for r in batch)
        result = d1.query(
            "INSERT OR REPLACE INTO chunks "
            "(chunk_id, doc, page, label, code, folder, language, pubdate, text) "
            f"VALUES {values}")

        if not result.get("success") and len(batch) > 1 and d1.too_big(result):
            half = len(batch) // 2
            queue.append(batch[half:])
            queue.append(batch[:half])
            continue

        if result.get("success"):
            fts = ",".join(
                "(" + escape(r[0]) + "," + escape(r[8][:3000]) + ")" for r in batch)
            # DELETE first. `chunks` has chunk_id as its PRIMARY KEY so the
            # insert above REPLACES an existing passage, but chunks_fts is a
            # virtual table with no key, where the same insert APPENDS. Three
            # force-uploads left 15,770 duplicate index rows, and fuse() in the
            # Worker adds a rank score PER OCCURRENCE — so a passage listed
            # four times outranked better matches on an upload artefact alone.
            ids = ",".join(escape(r[0]) for r in batch)
            d1.query(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ids})")
            d1.query(f"INSERT INTO chunks_fts (chunk_id, text) VALUES {fts}")
            sent += len(batch)
        else:
            failed += len(batch)
            message = str(result.get("errors"))[:140]
            if message not in seen_errors:
                seen_errors.add(message)
                tqdm.write(f"  failed: {message}")
        progress.update(len(batch))
        progress.set_postfix(ok=sent, fail=failed, refresh=False)
    progress.close()

    print(f"\nUploaded {sent:,}  |  failed {failed:,}")


if __name__ == "__main__":
    main()
