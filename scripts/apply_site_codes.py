"""
Give uncoded documents the code ISA's own session page already proves they have.

WHY THIS EXISTS
----------------
`build_folders.py` has matched a file's URL against ISA's session pages for
FOLDER placement since the cross-reference was built. It never wrote that code
back into `classified.canonical_code`, so the DISPLAY a person sees - the code
in the review page, the document label - stayed whatever classify.py's
sessionless-code guesswork produced. For "Composition of the 1st Council of
the International Seabed Authority" (ISBA/A/L.8), that guesswork gave FOUR
different answers across its own language siblings: session 2 for one file,
session 31 for another, and no code at all for two more - the classic
"session 1 and 2 codes get messed up" pattern Luca flagged repeatedly.

Checked directly: 1,154 of 11,508 uncoded documents have their file linked
from a live ISA session page, which states the code outright. This writes
those 1,154 codes in, using the SAME evidence already trusted for folders.

A NOTE ON WHAT THIS DOES NOT DECIDE
--------------------------------------
ISA's own page files ISBA/A/L.8 under SESSION 2, not session 1, even though
the document discusses "the 1st Council" - plausible, since council
composition from one session is often formally recorded in the next. This is
not overridden or guessed past: it is exactly what the standing instruction
asks for - show the raw data rather than infer a rule from an assumption.

Usage:
    python scripts/apply_site_codes.py --plan
    python scripts/apply_site_codes.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# The session digit is OPTIONAL in the code text itself. Most of what this
# script fixes is exactly the SESSIONLESS form - "ISBA/A/L.8", not
# "ISBA/2/A/L.8" - because the session comes from session_page_documents'
# `session` COLUMN, which the harvester reads from the page the document sits
# on, not from the code string. A pattern requiring a session digit in the
# code rejected every one of these on the first attempt.
CODE_PATTERN = re.compile(
    r"^ISBA/(?:\d+/)?(LTC|FC|A|C)/(?:(L|CRP|INF|WP)[./]?)?(\d+)"
    r"(?:/(Rev|Add|Corr)\.?(\d+))?", re.IGNORECASE)


def url_key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def find(connection: sqlite3.Connection) -> list[tuple]:
    # code + session + title, keyed by URL - the session comes from which
    # session PAGE the file was linked from, not parsed from the code text.
    site_by_url = {}
    for code, session, title, url in connection.execute(
            "SELECT code, session, title, file_url FROM session_page_documents "
            "WHERE code IS NOT NULL"):
        site_by_url[url_key(url)] = (code, session, title)

    rows = connection.execute("""
        SELECT c.row_key, d.url FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        WHERE c.canonical_code IS NULL OR c.canonical_code = ''
    """).fetchall()

    found = []
    for row_key, url in rows:
        hit = site_by_url.get(url_key(url))
        if not hit:
            continue
        code, session, title = hit
        if not session:
            continue                       # no session context, skip rather than guess
        match = CODE_PATTERN.match(code.upper())
        if not match:
            continue
        body, subtype, number, revtype, revnum = match.groups()
        found.append((row_key, code, int(session), body,
                      (subtype or "").upper(), int(number),
                      f"{revtype.title()}.{revnum}" if revtype else None, title))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    found = find(connection)
    print(f"{len(found):,} uncoded documents get a code from ISA's own session page\n")
    for row_key, code, session, body, subtype, number, rev, title in found[:15]:
        print(f"   row_key={row_key:<7} {code:24} S{session}  {(title or '')[:50]}")

    if args.apply:
        for row_key, code, session, body, subtype, number, rev, title in found:
            connection.execute("""
                UPDATE classified
                SET canonical_code = ?, session = ?, body = ?, subtype = ?,
                    doc_number = ?, revision = ?,
                    human_title = COALESCE(human_title, ?),
                    display_label = ? || CASE WHEN COALESCE(human_title, ?) IS NOT NULL
                        THEN ' - ' || COALESCE(human_title, ?) ELSE '' END,
                    identity_source = 'session_page'
                WHERE row_key = ?
            """, (code, session, body, subtype, number, rev, title,
                  code, title, title, row_key))
        connection.commit()
        print(f"\nset canonical_code on {len(found):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
