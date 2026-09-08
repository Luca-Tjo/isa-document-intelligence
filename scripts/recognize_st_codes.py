"""
Recognise ISA's internal-document codes: ISBA/ST/SGB, ISBA/ST/AI, ISBA/ST/IC.

WHY THESE WERE INVISIBLE
--------------------------
classify.py's CODE_PATTERN requires a session NUMBER right after "ISBA":

    ISBA[/\\-_]?(\\d{1,2})[/\\-_]?(LTC|FC|A|C|F)...

Internal documents are not session-numbered. ISA's own internal-documents page
(isa.org.jm/internal-documents/) names three series instead, each YEAR+NUMBER:

    ISBA/ST/SGB/YYYY/N   Secretary-General's Bulletins
    ISBA/ST/AI/YYYY/N    Administrative Instructions
    ISBA/ST/IC/YYYY/N    Information Circulars

The token after ISBA is "ST", not a digit, so the session-scheme regex never
matches and these documents kept no code at all. Luca: "Administrative
Instruction on Allowance for Study Expenses... There is a session code for this
one - ST means internal document so use these codes." Checked directly: 287
otherwise-uncoded documents carry one of these codes in the text of page 1.

WHY THIS IS A SEPARATE PASS, NOT A CHANGE TO classify.py
------------------------------------------------------------
classify.py DROPS AND REBUILDS `classified` from scratch (see PROJECT_STATE).
Re-running it this late would discard today's row-keyed work - folder_proposal,
content_duplicate, content_classification joins - built on the CURRENT row_keys.
Fixing the regex there is still the right long-term move (noted in
PROJECT_STATE), but this pass gets the codes recognised now without that risk:
it only sets `st_code` on rows that presently have none, and touches nothing
else.

Usage:
    python scripts/recognize_st_codes.py --plan
    python scripts/recognize_st_codes.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# These documents' own header reads "ISBA\nInternational Seabed Authority
# /ST/AI/2020/4/Rev.1" - "ISBA" and "/ST/..." are split across a line break
# by "International Seabed Authority", not adjacent. Requiring literal "ISBA"
# immediately before "ST" (as an earlier version of this pattern did) misses
# that header entirely and falls through to the first mid-body cross-
# reference instead (e.g. "Pursuant to ... the Staff Rules (ISBA/ST/SGB/
# 2020/1)") - silently mislabelling ~80% of matches with someone else's code.
# Dropping the "ISBA" requirement and taking the first match works because
# the header is physically first on the page; MAX_MATCH_POS below is a
# sanity check against documents where it still isn't (rare: a scan gap in
# the header itself), which are left uncoded rather than guessed at.
ST_PATTERN = re.compile(
    r"/ST[/\-_ ]?(SGB|AI|IC)[/\-_ ]?(\d{4})[/\-_ ]?(\d+)"
    r"(?:[/\-_ ]?(Rev|Add|Corr)\.?\s?(\d+))?",
    re.IGNORECASE,
)
MAX_MATCH_POS = 300

SERIES_NAME = {"SGB": "Secretary-Generals-Bulletins",
              "AI": "Administrative-Instructions",
              "IC": "Information-Circulars"}


def find(connection: sqlite3.Connection) -> list[tuple]:
    rows = connection.execute("""
        SELECT c.row_key, p.text FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        JOIN pages p ON p.sha256 = d.sha256 AND p.page_no = 1
        WHERE (c.canonical_code IS NULL OR c.canonical_code = '')
    """).fetchall()

    found = []
    for row_key, text in rows:
        match = ST_PATTERN.search(text or "")
        if not match or match.start() > MAX_MATCH_POS:
            continue
        series, year, number, revtype, revnum = match.groups()
        code = f"ISBA/ST/{series.upper()}/{year}/{int(number)}"
        if revtype:
            code += f"/{revtype.title()}.{revnum}"
        found.append((row_key, code, series.upper()))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    found = find(connection)

    print(f"{len(found):,} previously-uncoded documents carry an ISBA/ST/ code\n")
    by_series = Counter(series for _, _, series in found)
    for series, n in by_series.most_common():
        print(f"  {SERIES_NAME[series]:30} {n:>4}")

    if found:
        print("\nsample:")
        for row_key, code, _ in found[:10]:
            print(f"   row_key={row_key:<7} {code}")

    if args.apply:
        columns = {r[1] for r in connection.execute("PRAGMA table_info(classified)")}
        if "st_code" not in columns:
            connection.execute("ALTER TABLE classified ADD COLUMN st_code TEXT")
        connection.executemany(
            "UPDATE classified SET st_code = ? WHERE row_key = ?",
            [(code, row_key) for row_key, code, _ in found])
        connection.commit()
        print(f"\nset st_code on {len(found):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
