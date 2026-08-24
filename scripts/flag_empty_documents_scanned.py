"""
Flag documents that yielded almost nothing as scanned, so OCR can reach them.

WHY THIS IS A DOCUMENT-LEVEL RULE, NOT A WORD THRESHOLD
-------------------------------------------------------
`extract_text.py` marks a page scanned when it yields NO text and contains an
image. That test is right, and the obvious loosening of it is a trap already
recorded in PROJECT_STATE: "fewer than 100 words = scanned" flags 30% of all
pages — title pages, tables, section dividers — and is the difference between
OCR costing ~£70 and ~£0.70.

Re-measured on 2026-08-24, even a `<= 10 words` PAGE rule sweeps in 4,573 pages
and roughly doubles the OCR bill for blank versos.

But four chatbot-eligible briefing papers (`bp1`–`bp4`) are page images carrying
6–19 stray words, so `words == 0` never fires and OCR never looks at them. They
are in the corpus, quotable in principle, and contribute nothing.

The rule that separates those cases is about the DOCUMENT, not the page:

    a document where EVERY page yields almost nothing is a scan;
    a sparse page inside a readable document is not.

A section divider sits in a document with thousands of words elsewhere, so it is
never caught. A photographed briefing paper has nothing anywhere, so it is.
Measured: 16 blobs corpus-wide, against 4,573 pages for the naive rule.

WHY NOT PUT THIS IN extract_text.py
-----------------------------------
It belongs there eventually. Doing it there now means re-extracting 20,054
documents to change flags on 16, and `--retry-failed` deliberately does not
re-read successful rows. This is the same safe interim path taken by
`recognize_st_codes.py`: set what is needed directly, and leave the rule to be
folded into the extractor when it next changes.

Usage:
    python scripts/flag_empty_documents_scanned.py            # report only
    python scripts/flag_empty_documents_scanned.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

# A document qualifies only if NO page reaches this, and none is already
# flagged. Deliberately low: this is "the reader found essentially nothing",
# not "this page is short".
MAX_WORDS_PER_PAGE = 10

# Single-page documents are excluded. A one-page file with eight words may
# simply be a cover note, and there is no "every page is empty" evidence to
# draw on when there is only one page.
MIN_PAGES = 2


def candidates(connection: sqlite3.Connection) -> list[tuple]:
    return connection.execute(
        """
        SELECT p.sha256, COUNT(*) AS pages, SUM(p.words) AS words
        FROM pages p
        GROUP BY p.sha256
        HAVING MAX(p.words) <= ? AND SUM(p.scanned) = 0 AND COUNT(*) >= ?
        ORDER BY pages DESC
        """,
        (MAX_WORDS_PER_PAGE, MIN_PAGES),
    ).fetchall()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)
    rows = candidates(connection)

    total_pages = 0
    for sha, pages, words in rows:
        label = connection.execute(
            """SELECT COALESCE(cl.display_label, cl.title, '?'), cl.chatbot_eligible
               FROM classified cl JOIN downloads d ON d.row_key = cl.row_key
               WHERE d.sha256 = ? LIMIT 1""",
            (sha,)).fetchone()
        total_pages += pages
        print(f"  {sha[:10]}  {pages:>3} pages  {words:>4} words  "
              f"eligible={label[1] if label else '?'}  "
              f"{(label[0] if label else '?')[:46]}")

    print(f"\n{len(rows)} documents, {total_pages} pages")

    if not args.apply:
        print("\nReport only. Re-run with --apply to flag these for OCR.")
        connection.close()
        return

    # Only pages that actually yielded nothing get the flag. A document may be
    # 41 blank scans and one page with a readable heading; the heading does not
    # need re-reading, and paying to OCR it would be waste.
    flagged = 0
    for sha, _pages, _words in rows:
        cursor = connection.execute(
            "UPDATE pages SET scanned = 1 WHERE sha256 = ? AND words <= ?",
            (sha, MAX_WORDS_PER_PAGE))
        flagged += cursor.rowcount
    connection.commit()
    print(f"\nFlagged {flagged} pages as scanned. They are now visible to "
          f"ocr_scanned.py, which selects on scanned = 1.")
    connection.close()


if __name__ == "__main__":
    main()
