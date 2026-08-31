"""
Bring D1's FTS index back into agreement with the passages table.

TWO FAULTS, BOTH FOUND ON 2026-08-31, BOTH SILENT
--------------------------------------------------
`chunks_fts` is a standalone fts5 table — `chunk_id UNINDEXED, text` — populated
by the upload script rather than by a trigger on `chunks`. Nothing keeps the two
in step, and both ways they can drift hurt the answers without erroring.

**Orphans.** Every purge since the corpus was loaded left the index rows behind.
Before this ran, the index held 149,526 rows against 116,613 real passages.
Keyword search reads the index, and the Worker then fetches the passage text
from `chunks` and silently drops any id it cannot find (`.filter(Boolean)` in
`loadPassages`), so a stale row consumes a retrieval slot and returns nothing.

**Duplicates.** `chunks` has `chunk_id` as its PRIMARY KEY, so re-uploading a
passage REPLACES it. The virtual table has no key, so the same insert APPENDS.
This corpus has been force-uploaded three times, leaving 78,595 rows covering
62,825 distinct ids — some present four times.

The duplicates are the more damaging of the two. `fuse()` in the Worker
accumulates a Reciprocal Rank Fusion score PER OCCURRENCE, so a passage the
keyword search lists four times collects four score contributions and outranks
better matches on nothing but an upload artefact.

WHY IN BOUNDED BATCHES
----------------------
The single-statement form returns `D1 DB storage operation exceeded timeout
which caused object to be reset` on a large backlog. The rows deleted before the
reset do stay deleted, but relying on a crash to make progress is not a method,
so every statement here carries a LIMIT and the batch halves on a timeout.

Usage:
    python scripts/clean_fts_index.py --plan
    python scripts/clean_fts_index.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

START_BATCH = 4000
MIN_BATCH = 250


def state() -> tuple[int, int, int]:
    chunks = d1.scalar("SELECT COUNT(*) FROM chunks")
    rows = d1.scalar("SELECT COUNT(*) FROM chunks_fts")
    distinct = d1.scalar("SELECT COUNT(DISTINCT chunk_id) FROM chunks_fts")
    return chunks, rows, distinct


def report(chunks: int, rows: int, distinct: int) -> None:
    print("passages in chunks        : {:,}".format(chunks))
    print("rows in chunks_fts        : {:,}".format(rows))
    print("distinct ids in chunks_fts: {:,}".format(distinct))
    print("  duplicate rows          : {:,}".format(max(rows - distinct, 0)))
    print("  orphaned ids            : {:,}".format(max(distinct - chunks, 0)))
    print("  passages with no index  : {:,}".format(max(chunks - distinct, 0)))


def purge_loop(label: str, inner_sql: str, batch: int) -> int:
    """Delete in bounded batches until nothing is left to delete."""
    print("\n{}...".format(label))
    removed_total = 0
    while True:
        result = d1.query(
            "DELETE FROM chunks_fts WHERE rowid IN ({} LIMIT {})".format(inner_sql, batch))
        if not result.get("success"):
            message = str(result.get("errors"))
            if "timeout" in message.lower() and batch > MIN_BATCH:
                batch = max(batch // 2, MIN_BATCH)
                print("  timeout — retrying with a batch of {}".format(batch))
                continue
            print("  FAILED: " + message[:200])
            return removed_total
        changes = result["result"][0].get("meta", {}).get("changes", 0)
        if not changes:
            return removed_total
        removed_total += changes
        print("  removed {:>5}  (running total {:,})".format(changes, removed_total))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    d1.refresh_token()
    report(*state())

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        return

    # Duplicates first: it is the larger set here, and clearing it shrinks the
    # table the orphan scan then has to walk.
    purge_loop(
        "removing duplicate rows, keeping the first of each",
        "SELECT rowid FROM chunks_fts WHERE rowid NOT IN "
        "(SELECT MIN(rowid) FROM chunks_fts GROUP BY chunk_id)",
        START_BATCH)

    purge_loop(
        "removing rows whose passage no longer exists",
        "SELECT rowid FROM chunks_fts "
        "WHERE chunk_id NOT IN (SELECT chunk_id FROM chunks)",
        START_BATCH)

    print()
    chunks, rows, distinct = state()
    report(chunks, rows, distinct)
    if rows == distinct == chunks:
        print("\nOne index row per passage, exactly.")
    else:
        print("\nStill uneven — check before assuming this is drift. A passage "
              "with empty text is in `chunks` and legitimately has no index row.")


if __name__ == "__main__":
    main()
