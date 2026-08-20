"""
Give each REMP region its own internal structure, as Luca specified directly:

    REMPs/{Region}/                the REMP document itself, at the root
        Workshops/                 workshops that fed into the REMP
        Comments/                  comments and reviews of the draft REMP
        Other/                     everything else region-specific

WHY THIS COULDN'T REUSE THE DRAFT-REGULATION "COMMENTS" LOGIC
----------------------------------------------------------------
A draft regulation is filed under an ISBA code, and a comment names that code
in `responds_to`, so the two can be matched precisely. A REMP has no code - it
is identified by region name only - and checked directly against the data,
`responds_to` is null on every REMP-related row. The classifier was never
asked to name which REMP a comment discusses, only which CODE it responds to.
So this is a separate, subject-text-driven pass rather than an extension of the
existing relationship matching.

`kind` IS NOT RELIABLE HERE EITHER. Checked before writing rules: "Regional
Environmental Management Plan for the Northern Mid-Atlantic Ridge" - the REMP
document itself - came back kind=workshop_report, not official_document. Rules
below run on the SUBJECT TEXT, the same lesson already learned from the
Technical Studies and Internal-and-Administrative passes.

Usage:
    python scripts/subfolder_remps.py --plan
    python scripts/subfolder_remps.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# The REMP document itself: a title that IS the plan, not material about,
# around or in review of it. Checked FIRST and anchored to the start of the
# text, so "Development of a Regional Environmental Management Plan..." -
# background material, not the plan - does not match.
IS_THE_PLAN = re.compile(
    r"^(the\s+)?regional environmental management plans?\s+for\b", re.IGNORECASE)

WORKSHOP = re.compile(
    r"\bworkshop\b|intersessional working group", re.IGNORECASE)

COMMENTS = re.compile(
    r"\bcomments?\b|stakeholder consultation|\breview (of|template)\b",
    re.IGNORECASE)


def rows(connection: sqlite3.Connection) -> list[tuple]:
    return connection.execute("""
        SELECT fp.row_key, fp.folder, cc.subject, c.title
        FROM folder_proposal fp
        JOIN classified c ON c.row_key = fp.row_key
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN content_classification cc ON cc.sha256 = d.sha256
        WHERE fp.folder LIKE 'Protection-of-the-Marine-Environment/REMPs%'
    """).fetchall()


def resolve(folder: str, subject: str | None, title: str | None) -> tuple[str, str]:
    text = (subject or title or "").strip()
    if IS_THE_PLAN.match(text):
        return folder, "remp-document-itself"
    if WORKSHOP.search(text):
        return f"{folder}/Workshops", "remp-workshop"
    if COMMENTS.search(text):
        return f"{folder}/Comments", "remp-comment"
    return f"{folder}/Other", "remp-other"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    data = rows(connection)
    print(f"{len(data):,} documents under REMPs\n")

    updates = [(row_key, *resolve(folder, subject, title))
              for row_key, folder, subject, title in data]

    why = Counter(w for _, _, w in updates)
    for label, n in why.most_common():
        print(f"  {label:24} {n:>4}")

    folders = Counter(f for _, f, _ in updates)
    print(f"\ndistinct folders: {len(folders)}")
    for folder, n in sorted(folders.items()):
        print(f"  {n:>4}  {folder}")

    if args.apply:
        connection.executemany(
            "UPDATE folder_proposal SET folder = ?, why = ? WHERE row_key = ?",
            [(f, w, rk) for rk, f, w in updates])
        connection.commit()
        print(f"\nupdated {len(updates):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
