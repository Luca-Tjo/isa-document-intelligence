"""
Re-derive document codes from page-1 headers only, and measure the improvement.

A UN document prints its own symbol top-right on page 1. Codes further down are
citations. The original extraction searched the whole page and disagreed with
the filename 39.4% of the time — with the filename almost always correct.

This re-reads stored page text (no PDFs reopened, no cost) and reports how much
header-only extraction improves agreement before anything is applied.

Usage:
    python scripts/recheck_codes.py            # measure only
    python scripts/recheck_codes.py --apply    # write corrected codes
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# ISA covers print the symbol split around the organisation's name, and text
# extraction reads it in visual order:
#
#   "ISBA 国际海底管理局 /19/LTC/10 法律和技术委员会"
#   "ISBA International Seabed Authority /25/FC/2 Finance Committee"
#
# Requiring "ISBA" to sit immediately before "/19/" therefore missed the real
# symbol and matched a citation further down the page instead. Anything that is
# not a slash or digit is allowed between the two halves.
CODE_IN_TEXT = re.compile(
    r"\bISBA\b[^/\d]{0,60}/\s*(\d{1,2})\s*/\s*(A|C|LTC|FC)\s*/\s*"
    r"(?:(L|CRP|INF|WP)\s*\.?\s*)?(\d+)"
    r"(?:\s*/\s*(Add|Rev|Corr)\s*\.?\s*(\d+))?",
    re.IGNORECASE,
)
FILENAME_CODE = re.compile(
    r"ISBA[/\-_]?(\d{1,2})[/\-_]?(LTC|FC|A|C|F)[/\-_]?(?:(L|CRP|INF|WP)[./\-_]?)?(\d+)",
    re.IGNORECASE,
)
HEADER_CHARS = 400


def canonical(session, body, subtype, number, revtype=None, revnum=None) -> str:
    body = body.upper()
    body = "FC" if body == "F" else body
    subtype = (subtype or "").upper()
    code = f"ISBA/{int(session)}/{body}/"
    code += f"{subtype}.{int(number)}" if subtype else str(int(number))
    if revtype:
        code += f"/{revtype.title()}.{int(revnum)}"
    return code


def from_header(text: str) -> str | None:
    match = CODE_IN_TEXT.search((text or "")[:HEADER_CHARS])
    return canonical(*match.group(1, 2, 3, 4), match.group(5), match.group(6)) if match else None


def from_filename(title: str) -> str | None:
    match = FILENAME_CODE.search(title or "")
    return canonical(*match.group(1, 2, 3, 4)) if match else None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)

    rows = connection.execute("""
        SELECT e.sha256, e.code AS old_code, p.text, cl.title
        FROM extracted e
        JOIN pages p       ON p.sha256 = e.sha256 AND p.page_no = 1
        JOIN downloads d   ON d.sha256 = e.sha256
        JOIN classified cl ON cl.row_key = d.row_key
        GROUP BY e.sha256
    """).fetchall()

    agree_old = disagree_old = 0
    agree_new = disagree_new = 0
    lost = gained = 0
    updates = []
    examples = []

    for digest, old_code, page_text, filename in rows:
        new_code = from_header(page_text)
        file_code = from_filename(filename)

        if file_code:
            base = lambda c: "/".join(c.split("/")[:3]) if c else None
            if old_code:
                (agree_old := agree_old + 1) if base(old_code) == base(file_code) else \
                    (disagree_old := disagree_old + 1)
            if new_code:
                if base(new_code) == base(file_code):
                    agree_new += 1
                else:
                    disagree_new += 1
                    if len(examples) < 6:
                        examples.append((filename[:34], file_code, old_code, new_code))

        if old_code and not new_code:
            lost += 1
        if new_code and not old_code:
            gained += 1
        if new_code != old_code:
            updates.append((new_code, digest))

    print(f"Documents with page-1 text: {len(rows):,}\n")
    print("Agreement with the filename code (where a filename code exists):")
    total_old = agree_old + disagree_old
    total_new = agree_new + disagree_new
    if total_old:
        print(f"  whole-page search  {agree_old:>6,} agree / {disagree_old:>6,} disagree"
              f"   ({100*disagree_old/total_old:.1f}% wrong)")
    if total_new:
        print(f"  header only        {agree_new:>6,} agree / {disagree_new:>6,} disagree"
              f"   ({100*disagree_new/total_new:.1f}% wrong)")

    print(f"\n  codes no longer found (were citations)  {lost:,}")
    print(f"  codes newly found                       {gained:,}")
    print(f"  rows whose code changes                 {len(updates):,}")

    if examples:
        print("\nRemaining disagreements (filename / old / new):")
        for name, fc, old, new in examples:
            print(f"  {name:<36} {fc:<20} {str(old):<20} {str(new)}")

    if args.apply:
        connection.executemany(
            "UPDATE extracted SET code = ? WHERE sha256 = ?", updates)
        connection.commit()
        print(f"\nApplied {len(updates):,} corrections.")
    else:
        print("\nMeasurement only — pass --apply to write these corrections.")

    connection.close()


if __name__ == "__main__":
    main()
