"""
Subdivide the flat Internal-and-Administrative pile, and rescue the handful of
mining-code documents caught there by mistake.

WHY THIS EXISTS
----------------
The ST-coded series (Secretary-General's Bulletins, Administrative Instructions,
Information Circulars) already subdivide cleanly by series and year, matching
ISA's own internal-documents page. But 375 documents landed at the bare
Internal-and-Administrative root with no further structure - Luca: "Can there
be some sort of subfolders here to classify them."

Read before building any rule: the pile clusters into budget/finance, staff
policy, procurement calls for consultancy, and strategic-plan communications.
A handful are mining-code material that only landed here because the general
SUBJECT_RULES budget pattern matches the word "financial" wherever it appears -
"Test mining regulation proposal" and "Financial Payment System Modeling for
Polymetallic Nodules" are about the draft exploitation regulations, not the
Authority's own budget. Those are rerouted first.

Usage:
    python scripts/subfolder_internal_admin.py --plan
    python scripts/subfolder_internal_admin.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# Checked FIRST: material that only landed in Internal-and-Administrative
# because "financial" or "regulation" appears in the subject, but is actually
# about the draft exploitation regulations, not the Authority's own affairs.
RESCUE_RULES = [
    (r"test mining", "Mining-Code/Draft-Exploitation-Regulations/Test-Mining"),
    (r"payment system|payment mechanism|financial payment|"
     r"equitable sharing of financial",
     "Mining-Code/Draft-Exploitation-Regulations/Financial-Matters"),
    (r"cost recovery fee|financial terms", "Mining-Code/Draft-Exploitation-Regulations/Financial-Matters"),
]

SUBFOLDER_RULES = [
    (r"\bbudget\b|contribution.{0,15}(administrative )?budget|"
     r"finance committee|cost recovery|audit\b", "Budget-and-Finance"),
    (r"staff rule|staff regulation|sick leave|human resource|pension|"
     r"compensation package|internship programme|selection system",
     "Staff-Rules-and-Human-Resources"),
    (r"call for propos|call for consult|\bconsultanc|procurement|"
     r"translation service", "Procurement-and-Consultancies"),
    (r"strategic plan|communications? and stakeholder|contribution.{0,10}"
     r"(ocean conference|decade of ocean)|anniversary commemoration",
     "Strategic-Plans-and-Communications"),
    (r"logistical information|meeting services|opening remarks",
     "Meetings-and-Logistics"),
]


def rows(connection: sqlite3.Connection) -> list[tuple]:
    return connection.execute("""
        SELECT fp.row_key, cc.subject, c.title
        FROM folder_proposal fp
        JOIN classified c ON c.row_key = fp.row_key
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN content_classification cc ON cc.sha256 = d.sha256
        WHERE fp.folder = 'Internal-and-Administrative'
    """).fetchall()


def resolve(subject: str | None, title: str | None) -> tuple[str, str]:
    text = f"{subject or ''} {title or ''}".lower()
    for pattern, folder in RESCUE_RULES:
        if re.search(pattern, text):
            return folder, "rescued-to-mining-code"
    for pattern, folder in SUBFOLDER_RULES:
        if re.search(pattern, text):
            return f"Internal-and-Administrative/{folder}", "subfoldered"
    return "Internal-and-Administrative/General", "general"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    data = rows(connection)
    print(f"{len(data):,} documents in the flat pile\n")

    updates = [(row_key,) + resolve(subject, title) for row_key, subject, title in data]

    why = Counter(w for _, _, w in updates)
    for label, n in why.most_common():
        print(f"  {label:24} {n:>5,}")

    folders = Counter(f for _, f, _ in updates)
    print(f"\ndistinct folders: {len(folders)}")
    for folder, n in folders.most_common():
        print(f"  {n:>5,}  {folder}")

    if args.apply:
        connection.executemany(
            "UPDATE folder_proposal SET folder = ?, why = ? WHERE row_key = ?",
            [(f, w, rk) for rk, f, w in updates])
        connection.commit()
        print(f"\nupdated {len(updates):,} rows")

    connection.close()


if __name__ == "__main__":
    main()
