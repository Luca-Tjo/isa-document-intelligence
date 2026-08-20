"""
Rebuild folder_proposal from scratch, running every pass in the right order.

WHY THIS EXISTS
-----------------
build_folders.py --apply DROPS AND REWRITES folder_proposal wholesale (it has
to - a document's evidence can change between runs). Every pass after it -
match_technical_studies.py, subfolder_internal_admin.py, subfolder_remps.py,
and the explicit exclusions Luca asked for - refines specific rows on TOP of
that table. Re-running build_folders.py alone silently discards all of them.

This happened for real during the 2026-08-17 to 08-20 feedback round: an
alias fix needed re-running build_folders.py, which reverted two documents
Luca had explicitly asked excluded back into the tree, discovered only by
checking afterward. This script is the fix - one command, correct order,
every time a rule changes anywhere in the chain.

Usage:
    python scripts/rebuild_proposal.py
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT.parent / "data" / "metadata.sqlite"
PYTHON = sys.executable

# (script, args) in the order they must run. apply_site_codes.py must run
# FIRST - it writes classified.canonical_code, which build_folders.py --apply
# reads FROM when it rebuilds folder_proposal from scratch. Everything after
# that depends on folder_proposal already existing in the shape the previous
# step left it.
STEPS = [
    ("fix_session_numbers.py", ["--apply"]),
    ("apply_site_codes.py", ["--apply"]),
    ("build_folders.py", ["--apply"]),
    ("match_technical_studies.py", ["--apply"]),
    ("subfolder_internal_admin.py", ["--apply"]),
    ("subfolder_remps.py", ["--apply"]),
    ("regionalize_submissions.py", ["--apply"]),
]

# Explicit, one-off exclusions Luca asked for by name. Kept here rather than
# as a database migration so they survive build_folders.py rewriting the
# table, and so the reason is visible next to the row_key rather than only in
# a commit message.
EXCLUSIONS = [
    (12734, "luca-flagged-useless: Administration - the Secretariat "
            "(Annual Report 2022 Chapter 6)"),
    (21854, "luca-flagged-not-needed: Report of Secretary-General Lodge "
            "on status of implementation"),
    (14679, "luca-flagged-duplicate: Indicative Programme of Work (IndProg) - "
            "keep IndProg-3Jul (row 2664) instead"),
    (15160, "luca-flagged-delete: Notification of Submission of Chart 4726A"),
    (23954, "luca-flagged-delete: Morocco-DR10"),
    (23798, "luca-flagged-delete: Morocco-DR2"),
]


def run(script: str, args: list[str]) -> None:
    print(f"=== {script} {' '.join(args)} ===")
    result = subprocess.run([PYTHON, str(ROOT / script), *args], cwd=ROOT.parent)
    if result.returncode != 0:
        sys.exit(f"{script} failed (exit {result.returncode}) - stopping")


def apply_exclusions() -> None:
    connection = sqlite3.connect(str(DB), timeout=30)
    connection.executemany(
        "UPDATE folder_proposal SET folder = '_Excluded', why = ? WHERE row_key = ?",
        [(why, row_key) for row_key, why in EXCLUSIONS])
    connection.commit()
    print(f"re-applied {len(EXCLUSIONS)} explicit exclusions")
    connection.close()


def main() -> None:
    for script, args in STEPS:
        run(script, args)
    apply_exclusions()
    run("generate_proposal_review.py", [])
    print("\nfolder_proposal rebuilt end to end.")


if __name__ == "__main__":
    main()
