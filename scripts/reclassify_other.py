"""
Reclassify Other/ using the AI-recovered titles.

The original classifier could only read filenames, and a filename like `PEW_1`
or `Nom.docx` says nothing. Now that 11,700 documents carry a real title read
from page 1, the same documents can be sorted by what they actually are.

Rules match the TITLE first and fall back to the filename, so `PEW_1` is
classified by "Application for textual proposal to amend Regulation 97" rather
than by the four letters in its name.

Usage:
    python scripts/reclassify_other.py            # measure
    python scripts/reclassify_other.py --apply    # write
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# Ordered: first match wins, so specific patterns precede general ones.
TITLE_RULES = [
    ("Observer-Applications",
     r"observer status|application.{0,30}observer|request.{0,20}observer status"),

    ("Draft-Regulations",
     r"textual proposal|template for submission|draft regulation|"
     r"exploitation regulation|revised consolidated text|consolidated text|"
     r"facilitator.{0,20}text|president.{0,3}s text|amend regulation"),

    ("Contractors/Applications",
     r"plan of work for exploration|application.{0,40}approval.{0,30}plan of work|"
     r"extension of.{0,20}contract|exploration contract|contractor.{0,20}report"),

    # What a document IS beats what it is ABOUT. "Statement by the
    # Secretary-General on Environmental Management" is a statement, not an
    # environmental document, so this rule precedes the subject ones. The
    # environmental angle is still findable through collections.
    ("Statements-and-Interventions",
     r"^statement|statement (by|of|on|regarding)|intervention|"
     r"^remarks|opening address|closing statement|general statement"),

    ("Environmental",
     r"environmental (impact|management|assessment|guideline|baseline)|"
     r"regional environmental management|\bremp\b|"
     r"standard.{0,20}guideline.{0,30}environment"),

    ("Standards-and-Guidelines",
     r"standards and guidelines|guidelines for the preparation|"
     r"recommendations for the guidance"),

    ("Session-Support",
     r"provisional agenda|^agenda of|programme of work|indicative plan|"
     r"list of participants|journal of|side event|information note"),

    ("Governing-Texts",
     r"rules of procedure|mining code|financial regulation|staff regulation|"
     r"^regulations on prospecting"),

    ("Reports",
     r"^report (of|on|by)|annual report|report of the secretary-general|"
     r"^outcomes? report|workshop report|final report"),

    ("Decisions",
     r"^decision of|draft decision|decision relating to"),

    ("Capacity-Building-and-Outreach",
     r"training programme|capacity building|capacity-building|internship|"
     r"scholarship|call for (applications|proposals|interest|expressions)|"
     r"nomination (form|and recommendation)"),

    ("Administration",
     r"terms of reference|budget|financial statement|audit|"
     r"scale of assessment|contributions"),

    ("Publications",
     r"technical study|briefing paper|brochure|^study (of|on)"),

    ("Correspondence",
     r"note verbale|^letter (from|to|dated)|^communication from"),

    # --- second round, from inspecting what survived the first -------------
    ("Draft-Regulations",
     r"regulation \d+\s*(bis|ter|alt)?|proposal for regulation|"
     r"test mining|\bDR ?\d+"),

    ("Working-Documents",
     r"questionnaire|informal (intersessional|working)|intersessional (group|work)|"
     r"output of|working group|open-ended|\bIWG\b|\bOEWG\b|"
     r"fundamental questions|discussion paper|non-paper"),

    ("Contractors/Applications",
     r"^app[_\- ]|_app[_\- ]|\bPMS\b|periodic review|"
     r"training programme (obligation|placement)"),

    ("Publications",
     r"síntesis|sintesis|compendium|handbook|toolkit|factsheet|fact sheet"),
]

COMPILED = [(folder, re.compile(pattern, re.IGNORECASE))
            for folder, pattern in TITLE_RULES]


def classify(title: str | None, filename: str) -> str | None:
    for folder, pattern in COMPILED:
        if title and pattern.search(title):
            return folder
    for folder, pattern in COMPILED:
        if pattern.search(filename or ""):
            return folder
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)
    rows = connection.execute("""
        SELECT row_key, title, human_title, session, body
        FROM classified WHERE folder = 'Other'
    """).fetchall()

    updates = []
    assigned = Counter()
    examples = {}

    for row_key, filename, title, session, body in rows:
        # A document that knows its session and body belongs in the hierarchy,
        # whatever its subject matter.
        if session and body:
            folder = f"Sessions/Session-{session}/" + {
                "A": "Assembly", "C": "Council", "LTC": "LTC",
                "FC": "Finance-Committee", "F": "Finance-Committee",
            }.get(body, body)
        else:
            folder = classify(title, filename)

        if not folder:
            continue
        updates.append((folder, row_key))
        assigned[folder] += 1
        if folder not in examples:
            examples[folder] = (title or filename)[:64]

    print(f"Other/ holds {len(rows):,} files")
    print(f"  can be classified: {len(updates):,} ({100*len(updates)/max(len(rows),1):.0f}%)")
    print(f"  would remain:      {len(rows)-len(updates):,}\n")

    for folder, count in assigned.most_common():
        print(f"  {folder:<34} {count:>5}   e.g. {examples[folder][:46]}")

    if args.apply:
        connection.executemany(
            "UPDATE classified SET folder = ? WHERE row_key = ?", updates)
        connection.commit()
        left = connection.execute(
            "SELECT COUNT(*) FROM classified WHERE folder='Other'").fetchone()[0]
        total = connection.execute("SELECT COUNT(*) FROM classified").fetchone()[0]
        print(f"\nApplied. Other/ now holds {left:,} of {total:,} "
              f"({100*left/total:.1f}%)")
    else:
        print("\nMeasurement only — pass --apply to write these.")

    connection.close()


if __name__ == "__main__":
    main()
