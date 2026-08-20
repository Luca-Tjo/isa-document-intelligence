"""
Correct classified.session where a document's OWN subject names the session
it belongs to, and that disagrees with the stored value.

WHY THIS EXISTS
----------------
Luca: "Sessions/Session-3/General - None of these documents belong here -
delete." Checked: they were "Agenda for the 23rd session of the International
Seabed Authority", "Twenty-Third Session of the International Seabed
Authority", "Summary of decisions and documents from the 23rd Session" - all
filed under session=3. The stored session number was simply wrong; these
titles are unambiguous about which session they belong to.

WHY THE PATTERN IS NARROW, NOT "ANY SESSION NUMBER MENTIONED"
------------------------------------------------------------------
A broader first attempt matched 76 documents. Many were false leads of exactly
the kind already learned to distrust: "Poland's statement on the 26th
session" and "Transmission of letter from President of the 25th session" are
ABOUT another session, not misfiled records OF it - the same mentions-vs-is-
about trap the citation-code fix dealt with. Trusting them would have
repeated that mistake in a new place.

The pattern here only matches documents that ARE, structurally, a session's
own administrative record: an agenda, the session's own title, a summary of
its decisions. Anchored to the START of the subject so a passing reference
partway through a sentence cannot match.

A SECOND BUG CAUGHT WHILE BUILDING THIS
-------------------------------------------
"Twenty Fourth Session..." (a SPACE, not a hyphen) was extracting just
"Fourth" -> 4, proposing to change a CORRECT session=24 to a wrong 4. The
compound-ordinal dictionary only had hyphenated forms. Both spellings are now
included, and this exact row was verified excluded before anything ran.

Usage:
    python scripts/fix_session_numbers.py --plan
    python scripts/fix_session_numbers.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

WORDS_TO_NUM = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
    "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "twenty-first": 21, "twenty-second": 22,
    "twenty-third": 23, "twenty-fourth": 24, "twenty-fifth": 25,
    "twenty-sixth": 26, "twenty-seventh": 27, "twenty-eighth": 28,
    "twenty-ninth": 29, "thirtieth": 30, "thirty-first": 31, "thirty-second": 32,
}
for _key in list(WORDS_TO_NUM):
    if "-" in _key:
        WORDS_TO_NUM[_key.replace("-", " ")] = WORDS_TO_NUM[_key]

_ORDW = "|".join(sorted((re.escape(k) for k in WORDS_TO_NUM), key=len, reverse=True))

META = re.compile(
    rf"^(agenda for|provisional agenda for|draft agenda for)\s+the\s+(\d{{1,2}})(st|nd|rd|th)\s+session"
    rf"|^(\d{{1,2}})(st|nd|rd|th)\s+session"
    rf"|^(twenty|thirty)?[- ]?({_ORDW})\s+session\s+of\s+the"
    rf"|^summary of decisions and documents (from|of) the\s+(\d{{1,2}})(st|nd|rd|th)\s+session"
    rf"|^summary of decisions and documents (from|of) the\s+({_ORDW})\s+session",
    re.IGNORECASE)

WORD_SESSION = re.compile(rf"({_ORDW})\s+session", re.IGNORECASE)


def claimed_session(subject: str) -> int | None:
    match = META.match(subject.strip())
    if not match:
        return None
    digits = [g for g in match.groups() if g and g.isdigit()]
    if digits:
        return int(digits[0])
    word_match = WORD_SESSION.search(subject)
    if word_match:
        return WORDS_TO_NUM.get(word_match.group(1).lower())
    return None


def find(connection: sqlite3.Connection) -> list[tuple]:
    rows = connection.execute("""
        SELECT c.row_key, c.session, cc.subject FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN content_classification cc ON cc.sha256 = d.sha256
        WHERE c.session IS NOT NULL AND cc.subject IS NOT NULL
    """).fetchall()

    found = []
    for row_key, stored, subject in rows:
        claimed = claimed_session(subject)
        if claimed and 1 <= claimed <= 32 and claimed != stored:
            found.append((row_key, stored, claimed, subject))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    found = find(connection)
    print(f"{len(found):,} documents where the subject's own session claim "
          f"disagrees with the stored value\n")
    for row_key, stored, claimed, subject in found:
        print(f"   row_key={row_key:<7} S{stored} -> S{claimed}   {subject[:60]}")

    if args.apply:
        connection.executemany(
            "UPDATE classified SET session = ? WHERE row_key = ?",
            [(claimed, row_key) for row_key, _, claimed, _ in found])
        connection.commit()
        print(f"\nupdated {len(found):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
