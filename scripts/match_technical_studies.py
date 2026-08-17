"""
Resolve the 1,342 documents held back in Technical-Studies/Pending-Title-Match.

WHY THEY WERE HELD BACK
------------------------
`technical_study` was a catch-all in the content classifier: 1,715 of 2,966 came
back "external", implausible for a category that is normally ISA's own, and
ISA-Technical-Study-32 itself was one of the mislabelled ones. build_folders.py
therefore parked every technical_study document rather than trust the label.

WHAT THEY ACTUALLY ARE
-----------------------
Checked before writing any matching logic. Of 1,324 pending documents, 1,100 are
"external" and their subjects are Ecuador's mining legislation, DR 48bis
intersessional work, equalization measures, test mining proposals - genuine
subjects, just not technical studies. The model used the kind as a dumping
ground for "detailed document I couldn't place elsewhere."

THE FIX, IN TWO PASSES
-----------------------
1. The 33 NUMBERED studies (Technical Study 1-33) are matched by URL against
   ISA's own `publications` post type, joined through `cms_files`. This is the
   same authoritative join used for the session cross-reference - not a title
   guess. 35 files matched, all 33 numbers covered.

2. Everything else is re-run through build_folders.py's SUBJECT_RULES, the same
   rules already governing the rest of the tree. This is not new logic - it is
   giving these documents the pass they were denied because the model's `kind`
   could not be trusted for them. Only what STILL matches nothing about a
   Technical Study, and has no subject match, falls to a small residual pile.

Usage:
    python scripts/match_technical_studies.py --plan
    python scripts/match_technical_studies.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_folders import (SUBJECT_RULES, REGIONS, MINERALS, first_match,
                           slug, canonical_submitters, resolve_submitter,
                           consolidate)

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"


def url_key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def numbered_studies(connection: sqlite3.Connection) -> dict:
    """file url-key -> (number, title), from ISA's own publications catalogue."""
    out = {}
    rows = connection.execute("""
        SELECT p.title, f.file_url FROM cms_posts p
        JOIN cms_files f ON f.post_id = p.post_id
        WHERE p.post_type = 'publications' AND p.title LIKE 'Technical Study %'
    """).fetchall()
    for title, url in rows:
        match = re.match(r"Technical Study (\d+)\s*:?\s*(.*)", title)
        if match:
            out[url_key(url)] = (int(match.group(1)), match.group(2).strip())
    return out


def pending(connection: sqlite3.Connection) -> list[tuple]:
    return connection.execute("""
        SELECT fp.row_key, d.url, c.title, cc.subject, cc.origin, cc.kind,
               cc.submitter
        FROM folder_proposal fp
        JOIN classified c ON c.row_key = fp.row_key
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN content_classification cc ON cc.sha256 = d.sha256
        WHERE fp.folder LIKE 'Technical-Studies%Pending%'
    """).fetchall()


# Found by clustering the 1,324 subjects actually in this bucket, not guessed
# ahead of time. Draft-regulation intersessional work rarely says "draft
# regulation" outright - it says "payment mechanism", "test mining", "sponsoring
# state liability" - so the general SUBJECT_RULES missed nearly all of it and
# 1,304 of 1,324 fell to "unmatched" on the first attempt.
DR_TOPIC_RULES = [
    (r"underwater cultural heritage", "Mining-Code/Draft-Exploitation-Regulations/Underwater-Cultural-Heritage"),
    (r"test.{0,4}(/|\s)?pilot mining|test mining|pilot mining",
     "Mining-Code/Draft-Exploitation-Regulations/Test-Mining"),
    (r"payment (mechanism|system|regime)|royalty|financial term|equali[sz]ation|"
     r"profit share|environmental compensation fund|\becf\b",
     "Mining-Code/Draft-Exploitation-Regulations/Financial-Matters"),
    (r"inspection.{0,20}compliance|compliance.{0,20}enforcement|\benforcement\b",
     "Mining-Code/Draft-Exploitation-Regulations/Compliance-and-Enforcement"),
    (r"sponsoring state|\bliability\b", "Mining-Code/Draft-Exploitation-Regulations/Sponsoring-State-Liability"),
    (r"regulatory framework|draft regulatory|intersessional|"
     r"\bregulation\s+\d|\bdr\s*\d|coastal states?.{0,20}(right|interest)|"
     r"submarine cable|effective control|accommodation of activities",
     "Mining-Code/Draft-Exploitation-Regulations"),
    (r"status of contracts?\b", "Exploration-Contracts"),
    (r"strategic plan|communications? and stakeholder|job description|"
     r"consultant|anniversary commemoration|internal justice",
     "Internal-and-Administrative"),
    (r"national legislation|coastal.{0,12}legislation|domestic legislation",
     "Legal-and-Governing-Texts/National-Legislation"),
    (r"annex ii\b", "Legal-and-Governing-Texts"),
    (r"ecosystem service|natural capital", "Protection-of-the-Marine-Environment/General"),
    (r"\bact,?\s*(19|20)\d{2}\b|maritime zones? act|mining act",
     "Legal-and-Governing-Texts/National-Legislation"),
    (r"call for propos|call for consult|consultancy|translation service",
     "Internal-and-Administrative"),
    (r"matters to be considered by (the )?(assembly|council)",
     "Internal-and-Administrative"),
    (r"plan de ordenaci[oó]n ambiental|zona clarion",
     "Protection-of-the-Marine-Environment/REMPs/Clarion-Clipperton-Zone"),
    (r"endowment fund", "Capacity-Development-and-Training"),
    (r"compliance committee", "Mining-Code/Draft-Exploitation-Regulations/Compliance-and-Enforcement"),
    (r"reserved areas?\b", "Exploration-Contracts"),
]

# ISA's own publications_category names "Studies and Reports" as a category
# distinct from the numbered Technical Studies. Genuinely scientific or
# technical content that matches nothing above - fuzzy logic modelling of
# nodule resources, hydrothermal activity, DNA barcoding, geological models -
# belongs there rather than in a bucket implying nothing is known about it.
# Titles were read, not guessed: every stem below appeared in the residual.
SCIENTIFIC_STEMS = re.compile(
    r"model(l)?ing|hydrothermal|geolog|mineraliz|nodule|ferromanganese|"
    r"dna barcod|biodiversity|taxonom|species|habitat|sediment|bathymetr|"
    r"processing.{0,10}(world )?metal|discount rate|social science",
    re.IGNORECASE)


def resolve(row, studies: dict, official: dict) -> tuple[str, str]:
    row_key, url, title, subject, origin, kind, submitter = row

    # Pass 1: an authoritative URL match against ISA's numbered series.
    hit = studies.get(url_key(url))
    if hit:
        number, study_title = hit
        return (f"Technical-Studies-and-Publications/"
                f"Technical-Study-{number:02d}-{slug(study_title, 40)}", "numbered")

    # Pass 2: rules specific to what is actually in this bucket (see
    # DR_TOPIC_RULES), checked before the general rules because they are more
    # specific - "payment mechanism" would not otherwise match anything.
    text = f"{subject or ''} {title or ''}"
    dr_folder = first_match(DR_TOPIC_RULES, text)
    if dr_folder:
        if origin == "external" and submitter:
            who = slug(resolve_submitter(submitter, official), 40)
            return f"Member-and-Stakeholder-Submissions/{who}/{dr_folder}", "dr-topic-rescued"
        return dr_folder, "dr-topic-rescued"

    # Pass 3: the same general subject rules governing the rest of the tree.
    folder = first_match(SUBJECT_RULES, text)
    if folder:
        if folder.endswith("/REMPs"):
            folder += f"/{first_match(REGIONS, text) or 'General'}"
        elif folder == "Exploration-Contracts":
            folder += f"/{first_match(MINERALS, text) or 'General'}"
        if origin == "external" and submitter:
            who = slug(resolve_submitter(submitter, official), 40)
            return f"Member-and-Stakeholder-Submissions/{who}/{folder}", "subject-rescued"
        return folder, "subject-rescued"

    if SCIENTIFIC_STEMS.search(text):
        return "Technical-Studies-and-Publications/Studies-and-Reports", "scientific-content"

    # Genuinely nothing to go on. A named residual, not silence.
    return "Technical-Studies-and-Publications/Unmatched", "unmatched"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB), timeout=30)
    studies = numbered_studies(connection)
    official = canonical_submitters(connection)
    rows = pending(connection)

    print(f"{len(rows):,} documents pending, "
          f"{len(studies):,} numbered-study files known\n")

    updates = [(row[0],) + resolve(row, studies, official) for row in rows]
    updates = consolidate(updates, minimum=2)

    why = Counter(w for _, _, w in updates)
    print("RESOLVED BY")
    for label, n in why.most_common():
        print(f"  {label:20} {n:>6,}")

    folders = Counter(f for _, f, _ in updates)
    print(f"\ndistinct folders: {len(folders):,}")
    print("\ntop folders:")
    for folder, n in folders.most_common(15):
        print(f"  {n:>5,}  {folder}")

    titles = {row[0]: (row[3] or row[2] or "") for row in rows}
    unmatched = [titles[rk] for rk, f, w in updates if w == "unmatched"][:12]
    if unmatched:
        print(f"\nsample of the {why['unmatched']} still unmatched:")
        for title in unmatched:
            print(f"   {title[:70]}")

    if args.apply:
        connection.executemany(
            "UPDATE folder_proposal SET folder = ?, why = ? WHERE row_key = ?",
            [(f, w, rk) for rk, f, w in updates])
        connection.commit()
        print(f"\nupdated {len(updates):,} rows in folder_proposal")

    connection.close()


if __name__ == "__main__":
    main()
