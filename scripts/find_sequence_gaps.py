"""
Find gaps in ISA document number sequences.

WHY THIS EXISTS
---------------
Coverage percentages tell you how much you matched, not what you are missing.
ISA documents are numbered sequentially within each session and body, so a gap
is evidence of an absent document: if ISBA/31/A/2 and ISBA/31/A/4 are present
but ISBA/31/A/3 is not, something is missing that no coverage figure reveals.

This checks every series — Council, Assembly, LTC, Finance Committee, and each
sub-type (L. documents, CRP, INF, WP) — and reports the holes.

CAVEATS
-------
Not every gap is a problem. Document numbers are sometimes reserved and never
issued, withdrawn before publication, or issued under restricted circulation.
The output is a list of things worth checking, not a list of faults.

Usage:
    python scripts/find_sequence_gaps.py
    python scripts/find_sequence_gaps.py --session 31
    python scripts/find_sequence_gaps.py --max-gap 5
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "metadata.sqlite"

# Matches every code form seen in the corpus. Separators are optional because
# filenames routinely fuse session and body:
#
#   ISBA/31/C/L.3   ISBA_27_A_4    isba-31-ltc-5
#   isba-17c-12     isba-19ltc-7   isba25_a8      isba24-fc-2
#
# LTC and FC must precede A|C|F in the alternation, or "ltc" would match as "c"
# and mis-attribute Legal and Technical Commission documents to the Council.
CODE_PATTERN = re.compile(
    r"ISBA[/\-_]?(\d{1,2})[/\-_]?(LTC|FC|A|C|F)[/\-_]?"
    r"(?:(L|CRP|INF|WP)[./\-_]?)?"
    r"(\d+)",
    re.IGNORECASE,
)

BODY_NAMES = {
    "A": "Assembly",
    "C": "Council",
    "LTC": "Legal and Technical Commission",
    "FC": "Finance Committee",
    "F": "Finance Committee",
}


# Sessionless codes: ISBA/C/4/Rev.1, ISBA/A/5, isba-a-6. These are real, and
# in joint-document titles ISA frequently omits the session on the second code:
#
#   "ISBA/12/A/3- ISBA/C/4/Rev.1"   <- the second code means ISBA/12/C/4/Rev.1
#
# Without handling this, ISBA/12/C/4 looks like a missing document when it is
# simply catalogued under an abbreviated joint title.
SESSIONLESS_PATTERN = re.compile(
    r"ISBA[/\-_](LTC|FC|A|C|F)[/\-_](?:(L|CRP|INF|WP)[./\-_]?)?(\d+)",
    re.IGNORECASE,
)


def extract_codes(text: str) -> list[tuple[int, str, str, int]]:
    """
    Pull every ISBA code out of a string. Joint documents yield several.

    A sessionless code inherits the session of the nearest full code earlier in
    the same string, which is how ISA writes joint document titles.
    """
    text = text or ""
    found = []
    spans = []

    for match in CODE_PATTERN.finditer(text):
        session = int(match.group(1))
        body = match.group(2).upper()
        subtype = (match.group(3) or "").upper()
        number = int(match.group(4))
        if body == "F":
            body = "FC"
        found.append((session, body, subtype, number))
        spans.append((match.start(), match.end(), session))

    for match in SESSIONLESS_PATTERN.finditer(text):
        # Skip anything already consumed by the full-code pattern.
        if any(start <= match.start() < end for start, end, _ in spans):
            continue

        inherited = None
        for start, _end, session in spans:
            if start < match.start():
                inherited = session
        if inherited is None:
            continue        # genuinely sessionless — counted separately

        body = match.group(1).upper()
        if body == "F":
            body = "FC"
        found.append((inherited, body, (match.group(2) or "").upper(), int(match.group(3))))

    return found


def count_sessionless(connection) -> int:
    """Codes with no session at all, which no sequence check can place."""
    total = 0
    for table, column in (("cms_posts", "title"), ("csv_rows", "title")):
        for (text,) in connection.execute(f"SELECT {column} FROM {table}"):
            text = text or ""
            if CODE_PATTERN.search(text):
                continue
            if SESSIONLESS_PATTERN.search(text):
                total += 1
    return total


def collect_known_codes(connection: sqlite3.Connection) -> dict:
    """
    Build the set of document numbers we know exist, per series.

    Two sources: the WordPress catalogue titles (authoritative, properly
    formatted) and the CSV filenames (messier, but covers documents the
    catalogue never listed).
    """
    series = defaultdict(set)
    sources = defaultdict(lambda: defaultdict(set))

    for (title,) in connection.execute(
        "SELECT title FROM cms_posts WHERE title IS NOT NULL AND title != ''"
    ):
        for session, body, subtype, number in extract_codes(title):
            series[(session, body, subtype)].add(number)
            sources[(session, body, subtype)][number].add("catalogue")

    for (title,) in connection.execute(
        "SELECT title FROM csv_rows WHERE file_exists = 1"
    ):
        # Filenames use ISBA_31_C_4 and isba-31-c-4 forms too.
        for session, body, subtype, number in extract_codes(title):
            series[(session, body, subtype)].add(number)
            sources[(session, body, subtype)][number].add("inventory")

    return series, sources


def main() -> None:
    parser = argparse.ArgumentParser(description="Find gaps in ISA document sequences")
    parser.add_argument("--session", type=int, help="only check one session")
    parser.add_argument("--max-gap", type=int, default=10,
                        help="ignore runs of missing numbers longer than this "
                             "(default 10 — long runs usually mean the series ended)")
    parser.add_argument("--min-known", type=int, default=3,
                        help="skip series with fewer than this many known documents")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)
    series, _ = collect_known_codes(connection)

    print("=" * 72)
    print("DOCUMENT SEQUENCE GAP ANALYSIS")
    print("=" * 72)
    print("\nGaps are candidates for investigation, not confirmed faults —")
    print("numbers are sometimes reserved, withdrawn, or restricted.\n")

    total_gaps = 0
    series_with_gaps = 0

    for key in sorted(series.keys()):
        session, body, subtype = key
        if args.session and session != args.session:
            continue

        numbers = series[key]
        if len(numbers) < args.min_known:
            continue

        low, high = min(numbers), max(numbers)
        missing = [n for n in range(low, high + 1) if n not in numbers]
        if not missing:
            continue

        # Collapse consecutive missing numbers into runs.
        runs = []
        run_start = missing[0]
        previous = missing[0]
        for number in missing[1:]:
            if number == previous + 1:
                previous = number
                continue
            runs.append((run_start, previous))
            run_start = previous = number
        runs.append((run_start, previous))

        runs = [r for r in runs if (r[1] - r[0] + 1) <= args.max_gap]
        if not runs:
            continue

        series_with_gaps += 1
        label = f"ISBA/{session}/{body}"
        if subtype:
            label += f"/{subtype}."
        body_name = BODY_NAMES.get(body, body)

        print(f"{label:<22} {body_name}, session {session}")
        print(f"  have {len(numbers)} documents, numbered {low}-{high}")
        for start, end in runs:
            count = end - start + 1
            total_gaps += count
            gap_label = f"{start}" if start == end else f"{start}-{end}"
            marker = f"{label}/{gap_label}" if not subtype else f"{label}{gap_label}"
            print(f"  MISSING: {marker}   ({count} document{'s' if count > 1 else ''})")
        print()

    print("=" * 72)
    print(f"{series_with_gaps} series with gaps, {total_gaps} missing document numbers total")

    sessionless = count_sessionless(connection)
    if sessionless:
        print(f"\n{sessionless} codes carry no session number at all (ISBA/A/5, ISBA/C/11).")
        print("These cannot be placed in any sequence and are excluded from the counts above.")
    print("=" * 72)

    connection.close()


if __name__ == "__main__":
    main()
