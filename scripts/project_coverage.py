"""
Project how the 24,458 files get identified, layer by layer.

The catalogue join covers ~42%. This shows what handles the rest, so the plan
for the remaining files is grounded in measured counts rather than estimates.

Every file is stored, extracted and searchable regardless — identification
determines the quality of its label and folder, not whether it is included.
"""

import re
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "metadata.sqlite"

CODE = re.compile(r"ISBA[/\-_]?(\d{1,2})[/\-_]?(LTC|FC|A|C|F)[/\-_]?(?:(L|CRP|INF|WP)[./\-_]?)?(\d+)", re.I)
SESSIONLESS = re.compile(r"ISBA[/\-_](LTC|FC|A|C|F)[/\-_]", re.I)

FAMILIES = [
    ("Draft Regulation submissions", re.compile(r"[-_ ]DR[-_ ]?\d+", re.I)),
    ("sb-/fm- session series",       re.compile(r"^(sb|fm)-?\d{1,2}-", re.I)),
    ("Statements & interventions",   re.compile(r"statement|intervention|declaration|remarks", re.I)),
    ("Annexes",                      re.compile(r"annex", re.I)),
    ("Journals",                     re.compile(r"journal", re.I)),
    ("Nomination forms",             re.compile(r"nom[-_]?form|nomination", re.I)),
    ("Workshops & training",         re.compile(r"workshop|training|webinar", re.I)),
    ("Indicative Plan of Work",      re.compile(r"^ipw", re.I)),
    ("Calls for Proposals",          re.compile(r"^cfp[-_]", re.I)),
    ("Notes Verbales",               re.compile(r"^nv[-_.]", re.I)),
    ("Secretariat (ST) documents",   re.compile(r"^isba[-_]st[-_]", re.I)),
    ("Legacy sd-/rop- series",       re.compile(r"^(sd|rop)[-_]?\d", re.I)),
    ("Technical Studies",            re.compile(r"^(ts|tstudy|techstudy)\d|technical.study", re.I)),
    ("UN symbol only",               re.compile(r"^\d{6,7}[A-Za-z]?(\.pdf)?$", re.I)),
]

connection = sqlite3.connect(DB)

rows = connection.execute("""
    SELECT c.title, (EXISTS(SELECT 1 FROM cms_files f WHERE f.normalised_url = c.normalised_url))
    FROM csv_rows c WHERE c.file_exists = 1
""").fetchall()

total = len(rows)
matched = [t for t, m in rows if m]
unmatched = [t for t, m in rows if not m]

print("=" * 70)
print("HOW EVERY FILE GETS IDENTIFIED")
print("=" * 70)
print(f"\nLive files: {total:,}\n")
print(f"  Layer 1 — WordPress catalogue join      {len(matched):>6,}  ({100*len(matched)/total:.1f}%)")
print(f"            canonical code + human title + all language versions")

remaining = list(unmatched)

by_code = [t for t in remaining if CODE.search(t)]
remaining = [t for t in remaining if not CODE.search(t)]
print(f"\n  Layer 2 — ISBA code parsed from filename {len(by_code):>6,}  ({100*len(by_code)/total:.1f}%)")
print(f"            e.g. isba-27c-4, ISBA_31_LTC_5 -> session + body + number")

sessionless = [t for t in remaining if SESSIONLESS.search(t)]
remaining = [t for t in remaining if not SESSIONLESS.search(t)]
if sessionless:
    print(f"\n  Layer 2b — sessionless ISBA code        {len(sessionless):>6,}  ({100*len(sessionless)/total:.1f}%)")
    print(f"            e.g. ISBA/A/5 -> body known, session from document text")

print(f"\n  Layer 3 — filename family rules:")
family_total = 0
for name, pattern in FAMILIES:
    hits = [t for t in remaining if pattern.search(t)]
    if hits:
        remaining = [t for t in remaining if not pattern.search(t)]
        family_total += len(hits)
        print(f"            {name:<32} {len(hits):>5,}")
print(f"            {'subtotal':<32} {family_total:>5,}  ({100*family_total/total:.1f}%)")

print(f"\n  Layer 4 — leading-token clustering + Step 5b content reading")
print(f"            {len(remaining):>6,}  ({100*len(remaining)/total:.1f}%)")
print(f"            grouped by shared prefix; residue identified by reading page 1")

identified = total - len(remaining)
print(f"\n{'-' * 70}")
print(f"  Identified by rules before content reading: {identified:,} ({100*identified/total:.1f}%)")
print(f"  Requiring content-based identification:     {len(remaining):,} ({100*len(remaining)/total:.1f}%)")
print("-" * 70)

print("\nSample of what reaches Layer 4:")
for title in remaining[:12]:
    print(f"    {title[:64]}")

connection.close()
