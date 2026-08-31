"""
Recognise the Council's informal-working-group document codes.

THE GAP
-------
`CODE_PATTERN` expects `ISBA/{session}/{A|C|LTC|FC}/...`. The Council's informal
working groups insert a segment the pattern has no room for:

    ISBA/27/C/IWG/ENV/CRP.1        environment working group
    ISBA/28/C/IWG/IM/CRP.2         institutional matters
    ISBA/28/C/IWG/ICE/CRP.1/Rev.1  inspection, compliance and enforcement

So these documents matched nothing, got no code, never reached `Sessions/`, and
scattered into `Unsorted`, `Correspondence` and even
`Member-and-Stakeholder-Submissions`. 113 documents, of which only 23 were
chatbot-eligible.

WHY IT MATTERS MORE THAN THE COUNT SUGGESTS
-------------------------------------------
These are the **Co-Facilitators' negotiating texts of the draft exploitation
regulations** — the live drafting of the Mining Code across sessions 27 and 28,
and among the most-asked-about documents ISA holds. Worse than being missing,
they were being tiered SECONDARY: with no code they fell through to
`content_classification`, which had called them `technical_study` / `external`
— the catch-all field PROJECT_STATE already warns is unreliable. A negotiating
text prepared by the Council's own facilitators was therefore being treated as
an outside comment.

This is the third code family the parser has had to be taught, after the ST
series (`recognize_st_codes.py`) and the split-around-the-organisation-name
covers. The pattern is always the same: ISA's real symbols are more varied than
any regex written from a sample.

SAME SAFE PATH AS recognize_st_codes.py
---------------------------------------
Sets the code directly rather than re-running `classify.py`, which DROPS and
rebuilds `classified` and would destroy the row-keyed work
(`folder_proposal`, `content_duplicate`, `chatbot_source`,
`chatbot_language_ok`). The regex belongs in `classify.py` eventually.

Usage:
    python scripts/recognize_iwg_codes.py            # report only
    python scripts/recognize_iwg_codes.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

# Read from the HEADER only, for the reason the whole project learned in
# August: a code further down the page is a citation of another document, and
# trusting it assigned ~1,000 documents someone else's identity.
HEADER_CHARS = 1200

# And the code must appear at the very TOP of that header, not merely inside it.
#
# 53 files print `ISBA/27/C/IWG/ENV/CRP.1` on page 1, but only a few ARE that
# document; the rest are ACOPS submission templates whose form reads "...during
# the 27th session ... ISBA/27/C/IWG/ENV/CRP.1". Same shape as ISBA/25/C/WP.1
# being worn by 181 files of which two were the regulations.
#
# The separation is not a judgement call — measured across all 113 candidates,
# the start position is bimodal with an EMPTY gap between 40 and 79:
#
#     position 0        29 documents   its own symbol, printed top-right
#     position 1-39     16 documents   same, after a language or date token
#     position 40-79     0 documents   <- the gap
#     position 80-199    3 documents
#     position 200-599  45 documents   inside a sentence: a citation
#     position 600+     20 documents
#
# The cut is placed in that gap rather than at a round number. Anything beyond
# it keeps no code: a missing code is a missed opportunity, a wrong code is a
# confidently wrong citation, and this project has already paid for the latter.
MAX_CODE_START = 40

IWG_CODE = re.compile(
    r"ISBA\s*/\s*(\d{1,2})\s*/\s*([AC])\s*/\s*IWG\s*/\s*([A-Z]{2,4})\s*/\s*"
    r"(CRP|WP|L|INF)\s*\.?\s*(\d+)"
    r"(?:\s*/\s*(Rev|Add|Corr)\s*\.?\s*(\d+))?",
    re.IGNORECASE,
)

BODY_FOLDER = {"C": "Council", "A": "Assembly"}


def normalise(match: re.Match) -> tuple[str, int, str]:
    session = int(match.group(1))
    body = match.group(2).upper()
    group = match.group(3).upper()
    kind = match.group(4).upper()
    number = int(match.group(5))
    code = f"ISBA/{session}/{body}/IWG/{group}/{kind}.{number}"
    if match.group(6):
        code += f"/{match.group(6).title()}.{int(match.group(7))}"
    return code, session, body


def find(connection: sqlite3.Connection) -> list[tuple]:
    rows = connection.execute("""
        SELECT DISTINCT d.sha256 FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE cl.canonical_code IS NULL OR cl.canonical_code = ''
    """).fetchall()

    found = []
    for (sha,) in rows:
        page = connection.execute(
            "SELECT text FROM pages WHERE sha256 = ? ORDER BY page_no LIMIT 1",
            (sha,)).fetchone()
        if not page or not page[0]:
            continue
        match = IWG_CODE.search(page[0][:HEADER_CHARS])
        if match and match.start() < MAX_CODE_START:
            found.append((sha,) + normalise(match))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH, timeout=60)
    found = find(connection)
    print(f"documents printing an IWG code with no code recognised: {len(found)}")

    eligible_before = connection.execute("""
        SELECT COUNT(*) FROM classified WHERE chatbot_eligible = 1""").fetchone()[0]

    by_code = {}
    for sha, code, session, body in found:
        by_code.setdefault(code, []).append(sha)
    print(f"distinct codes: {len(by_code)}\n")
    for code in sorted(by_code)[:20]:
        print(f"  {code:<34} {len(by_code[code])} file(s)")
    if len(by_code) > 20:
        print(f"  ... and {len(by_code) - 20} more")

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        connection.close()
        return

    updated = 0
    for sha, code, session, body in found:
        folder = f"Sessions/Session-{session}/{BODY_FOLDER.get(body, 'Council')}"
        # These ARE session documents of the Council, so they take the same
        # eligibility as any other coded session document. The language rule is
        # applied separately by apply_language_rule.py.
        cursor = connection.execute("""
            UPDATE classified
               SET canonical_code = ?, session = ?, body = ?, folder = ?,
                   chatbot_eligible = 1
             WHERE row_key IN (SELECT row_key FROM downloads WHERE sha256 = ?)
               AND (canonical_code IS NULL OR canonical_code = '')""",
            (code, session, body, folder, sha))
        updated += cursor.rowcount
    connection.commit()

    eligible_after = connection.execute("""
        SELECT COUNT(*) FROM classified WHERE chatbot_eligible = 1""").fetchone()[0]
    print(f"\nrows updated              : {updated}")
    print(f"chatbot-eligible rows     : {eligible_before} -> {eligible_after}")
    print("\nRe-run apply_language_rule.py, then verify_d1_matches_target.py.")
    connection.close()


if __name__ == "__main__":
    main()
