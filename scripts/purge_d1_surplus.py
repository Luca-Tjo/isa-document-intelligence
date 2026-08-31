"""
Delete from D1 the passages that should no longer be there.

Reads `data/d1_surplus.txt`, which `verify_d1_matches_target.py` writes by
comparing D1's LIVE content against the target — never against the local
`d1_sent` table, which records "sent at some point", is never decremented, and
has produced a wrong answer twice (27,009 passages reported as live
contamination that had already been deleted; 2,025 reported as present that
were not).

WHY THERE WAS NO PURGE SCRIPT BEFORE
------------------------------------
Every earlier removal was a one-off buried inside the script that caused it —
`fix_citation_codes.py --purge-d1`. That is how the "recompute the rule to find
the rows" bug arose: `--apply` had already cleared `canonical_code`, so
recomputing afterwards matched nothing and the purge silently did no work. A
purge must read an explicit LIST of ids, produced before anything changed.

WHY THE TWO TABLES ARE HANDLED DIFFERENTLY
------------------------------------------
`chunks` has `chunk_id` as its PRIMARY KEY, so deleting a batch is an index
lookup. `chunks_fts` is a separate fts5 table declared `chunk_id UNINDEXED`,
with no trigger keeping it in step — deleting from it by chunk_id scans the
whole index, so doing that once per batch would scan it hundreds of times. One
statement against what `chunks` now holds does the same job once.

Clearing it is not optional. Keyword search reads `chunks_fts`, and an id it
returns that `chunks` no longer holds is silently dropped when the passage text
is fetched — so every stale row quietly eats a slot in every answer.

Usage:
    python scripts/purge_d1_surplus.py --plan
    python scripts/purge_d1_surplus.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
SURPLUS = ROOT / "data" / "d1_surplus.txt"
BATCH = 200


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if not SURPLUS.exists():
        raise SystemExit("No data/d1_surplus.txt — run verify_d1_matches_target.py --write")

    ids = [line.strip() for line in SURPLUS.read_text(encoding="utf-8").splitlines()
           if line.strip()]
    print("{:,} passages listed for deletion".format(len(ids)))

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        return

    d1.refresh_token()

    deleted = failed = 0
    seen_errors: set[str] = set()
    progress = tqdm(total=len(ids), unit="row", ncols=80)
    for start in range(0, len(ids), BATCH):
        batch = ids[start:start + BATCH]
        placeholders = ",".join(d1.escape(c) for c in batch)
        result = d1.query("DELETE FROM chunks WHERE chunk_id IN ({})".format(placeholders))
        if result.get("success"):
            deleted += len(batch)
        else:
            failed += len(batch)
            message = str(result.get("errors"))
            if message not in seen_errors:
                seen_errors.add(message)
                print("\n  " + message[:160])
        progress.update(len(batch))
        progress.set_postfix(ok=deleted, fail=failed, refresh=False)
    progress.close()
    print("\nDeleted from chunks: {:,}  |  failed {:,}".format(deleted, failed))

    print("\nclearing orphaned rows from the FTS index (one statement)...")
    result = d1.query(
        "DELETE FROM chunks_fts WHERE chunk_id NOT IN (SELECT chunk_id FROM chunks)")
    if result.get("success"):
        meta = result.get("result", [{}])[0].get("meta", {})
        print("  removed {} FTS rows".format(meta.get("changes", "unknown")))
    else:
        print("  FAILED: " + str(result.get("errors"))[:200])
        print("  keyword search will return ids the fetch step drops until this is fixed")

    print("\nRe-run verify_d1_matches_target.py to confirm.")


if __name__ == "__main__":
    main()
