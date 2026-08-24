"""
Check what is ACTUALLY live in D1 against what should be, and write the gap.

WHY THIS IS A SCRIPT AND NOT A QUERY SOMEONE REMEMBERS
------------------------------------------------------
This comparison has now been needed three times (2026-08-21, and twice on
2026-08-24) and was done ad hoc each time. Worse, the naive version of it has
been WRONG twice, in the same way: joining against the local `d1_sent` table.

`d1_sent` records "sent at some point" and is never decremented. The
citation-code fix purged 8,884 rows from D1 and left `d1_sent` untouched, so a
check built on it reported 27,009 passages as live contamination that had
already been deleted - a wrong number that reached Luca before it was caught.
A later run found the mirror-image error: 2,025 chunks that should exist did
not, because they had been uploaded and then purged, and `d1_sent` still
claimed they were fine.

**Never trust local bookkeeping about a remote database.** The only method that
has held up is the one here: pull every chunk_id actually live in D1 right now,
by paginated query, and compare that set against the target derived from
`classified`.

THE TARGET IS BY CONTENT, NOT BY ROW
------------------------------------
A chunk belongs in D1 if its sha256 is claimed by ANY chatbot-eligible row.
One physical file often has several `classified` rows, and eligibility is a
property of the document, not of whichever row happens to be joined first -
that assumption, as `LIMIT 1`, is what hid documents from the corpus until the
2026-08-24 audit.

Usage:
    python scripts/verify_d1_matches_target.py           # report only
    python scripts/verify_d1_matches_target.py --write   # also write the gap files

`--write` produces `data/d1_missing.txt` for `force_upload_missing.py`, and
`data/d1_surplus.txt` listing anything live that should not be.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
PAGE = 10_000


def live_chunk_ids() -> set[str]:
    """Every chunk_id in D1 right now, read from D1 itself."""
    found: set[str] = set()
    last = ""
    while True:
        result = d1.query(
            "SELECT chunk_id FROM chunks WHERE chunk_id > ? "
            "ORDER BY chunk_id LIMIT ?", [last, PAGE])
        if not result.get("success"):
            raise SystemExit(f"D1 query failed: {result.get('errors')}")
        rows = result["result"][0]["results"]
        if not rows:
            return found
        for row in rows:
            found.add(row["chunk_id"])
        last = rows[-1]["chunk_id"]
        print(f"  read {len(found):,} live chunk_ids...", end="\r", flush=True)


def target_chunk_ids(connection: sqlite3.Connection) -> set[str]:
    """
    Chunks the chatbot may quote: in scope by source AND by language.

    Two conditions, deliberately kept as separate columns rather than merged.
    `chatbot_eligible` is "this document is in scope", audited against ISA's own
    pages by `audit_chatbot_corpus.py`. `chatbot_language_ok` is Luca's rule of
    2026-08-24 — English is the primary version, and a translation is only
    quotable when there is no English one. Merging them would make an audit
    against ISA's pages look as though documents were missing when they are
    simply held in another language.
    """
    return {row[0] for row in connection.execute("""
        SELECT ch.chunk_id FROM chunks ch
        WHERE EXISTS (
            SELECT 1 FROM downloads d
            JOIN classified cl ON cl.row_key = d.row_key
            WHERE d.sha256 = ch.sha256 AND cl.chatbot_eligible = 1
              AND cl.chatbot_language_ok = 1)
    """)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)
    target = target_chunk_ids(connection)
    print(f"target (chatbot-eligible passages): {len(target):,}")

    d1.refresh_token()
    live = live_chunk_ids()
    print(f"live in D1                        : {len(live):,}        ")

    missing = target - live
    surplus = live - target
    print(f"\nmissing from D1 : {len(missing):,}")
    print(f"live but should not be : {len(surplus):,}")

    if not missing and not surplus:
        print("\nEXACT MATCH.")
    elif args.write:
        (ROOT / "data" / "d1_missing.txt").write_text(
            "\n".join(sorted(missing)), encoding="utf-8")
        (ROOT / "data" / "d1_surplus.txt").write_text(
            "\n".join(sorted(surplus)), encoding="utf-8")
        print("\nWrote data/d1_missing.txt and data/d1_surplus.txt")
    else:
        print("\nReport only. Re-run with --write to record the gap.")

    connection.close()


if __name__ == "__main__":
    main()
