"""
Apply extracted and AI-derived metadata to the document registry.

PRECEDENCE — most trustworthy source wins
-----------------------------------------
  1. WordPress catalogue   verified ISA metadata; never overwritten
  2. Code found in the document text   the document stating its own symbol
  3. AI-read title   only where the catalogue has none
  4. Filename   last resort

The point is that enrichment FILLS GAPS. It never replaces data ISA has
already published, because a model reading a scanned cover is less reliable
than ISA's own catalogue entry.

Usage:
    python scripts/apply_enrichment.py --dry-run   # show what would change
    python scripts/apply_enrichment.py             # apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classify import CONFIG, folder_for, parse_code  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"
LABEL_SEPARATOR = "–"          # U+2013 EN DASH


# A title shared by more than this many documents identifies none of them.
GENERIC_TITLE_THRESHOLD = 5


def build_label(code: str | None, title: str | None, fallback: str,
                thread: str | None = None, submitter: str | None = None,
                generic: bool = False) -> str:
    """
    Compose a label that actually distinguishes this document from its siblings.

    Submissions on the draft regulations are written on a shared ISA template,
    so the AI correctly reads the template header — and 698 documents end up
    called "Template for Submission of Textual Proposals During the 27th
    Session". Accurate, and useless in a list.

    What separates them is which regulation they address and who submitted it,
    both of which the classifier already extracted from the filename. For a
    generic title those lead, so the list reads:

        DR-33 – China – Template for Submission of Textual Proposals
        DR-33 – Norway – Template for Submission of Textual Proposals
    """
    parts: list[str] = []

    if generic:
        if thread:
            parts.append(thread)
        if submitter:
            parts.append(submitter)

    if code:
        parts.append(code)
    if title:
        parts.append(title)

    if not parts:
        return fallback

    label = f" {LABEL_SEPARATOR} ".join(parts)

    # If a generic title still has nothing to distinguish it, keep the filename
    # as a last-resort discriminator rather than emit a duplicate row.
    if generic and not thread and not submitter and not code:
        label = f"{label} ({fallback})"
    return label


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)

    # Join each classified row to whatever the extraction and AI passes found
    # for its blob. A blob can back several rows (duplicates), so every row
    # sharing that content benefits.
    # Titles shared by many documents identify none of them individually.
    generic_titles = {
        row[0] for row in connection.execute(f"""
            SELECT title FROM ai_enrichment WHERE title IS NOT NULL
            GROUP BY title HAVING COUNT(*) > {GENERIC_TITLE_THRESHOLD}
        """)
    }
    print(f"Generic titles detected (shared by >{GENERIC_TITLE_THRESHOLD} documents): "
          f"{len(generic_titles):,}\n")

    rows = connection.execute("""
        SELECT c.row_key, c.title, c.canonical_code, c.human_title,
               c.language, c.language_conf, c.display_label,
               c.thread, c.submitter, c.folder,
               e.code            AS text_code,
               e.internal_date   AS text_date,
               a.title           AS ai_title,
               a.language        AS ai_language,
               a.code            AS ai_code,
               a.date            AS ai_date,
               a.confidence      AS ai_confidence
        FROM classified c
        JOIN downloads d   ON d.row_key = c.row_key
        LEFT JOIN extracted e     ON e.sha256 = d.sha256
        LEFT JOIN ai_enrichment a ON a.sha256 = d.sha256
    """).fetchall()

    updates = []
    stats = {
        "title_from_ai": 0, "code_from_text": 0, "code_from_ai": 0,
        "date_recovered": 0, "language_corrected": 0, "label_changed": 0,
    }

    stats["generic_disambiguated"] = 0

    stats["moved_to_session"] = 0

    for (row_key, filename, code, human_title, language, language_conf,
         old_label, thread, submitter, old_folder, text_code, text_date,
         ai_title, ai_language, ai_code, ai_date, ai_confidence) in rows:

        new_code = code
        new_title = human_title
        new_language = language
        new_date = None

        # --- code: filename first, document header only as a fallback -------
        #
        # An earlier version preferred the code read from the document, on the
        # reasoning that a document stating its own symbol beats a filename.
        # Checked against filenames, 37.3% of those codes disagreed — because
        # UN documents cite other documents on page 1 and the first match was
        # often a citation. Restricting extraction to the header cut that to
        # 17.7%, but ISA's own filename was right in every case inspected.
        #
        # So the filename wins where it exists; the header fills genuine gaps.
        if not new_code and text_code:
            new_code = text_code
            stats["code_from_text"] += 1
        elif not new_code and ai_code:
            new_code = ai_code
            stats["code_from_ai"] += 1

        # --- title: fill gaps only, never overwrite the catalogue -----------
        if (not new_title) and ai_title and ai_confidence != "low":
            new_title = ai_title
            stats["title_from_ai"] += 1

        # --- language: the AI read the document; a filename suffix guessed --
        if ai_language and (not new_language or (language_conf or 0) < 0.8):
            if ai_language != new_language:
                stats["language_corrected"] += 1
            new_language = ai_language

        # --- publication date printed inside the document -------------------
        if text_date or ai_date:
            new_date = text_date or ai_date
            stats["date_recovered"] += 1

        # --- folder: route into the session hierarchy once a code is known ---
        #
        # The classifier runs BEFORE codes are read from document text, so a
        # document whose code only appears inside the PDF was filed by filename
        # alone — 2,351 official documents ended up outside Sessions/. Now that
        # the code is known, put them where they belong.
        new_folder = old_folder
        if new_code and not old_folder.startswith("Sessions/"):
            parts = parse_code(new_code)
            if parts and parts["body"] in CONFIG["bodies"]:
                new_folder = folder_for(parts)
                stats["moved_to_session"] += 1

        is_generic = bool(new_title) and new_title in generic_titles
        if is_generic:
            stats["generic_disambiguated"] += 1

        new_label = build_label(new_code, new_title, filename,
                                thread=thread, submitter=submitter,
                                generic=is_generic)
        if new_label != old_label:
            stats["label_changed"] += 1

        updates.append((new_code, new_title, new_language, new_date,
                        new_label, new_folder, row_key))

    print(f"Rows examined: {len(rows):,}\n")
    for key, value in stats.items():
        print(f"  {key.replace('_', ' '):<22} {value:>7,}")

    if args.dry_run:
        print("\nDry run — nothing written. Sample of changes:\n")
        for new_code, new_title, _, _, new_label, _, row_key in updates[:12]:
            old = connection.execute(
                "SELECT display_label FROM classified WHERE row_key = ?", (row_key,)
            ).fetchone()[0]
            if old != new_label:
                print(f"  was : {old[:74]}")
                print(f"  now : {new_label[:74]}\n")
        connection.close()
        return

    try:
        connection.execute("ALTER TABLE classified ADD COLUMN publication_date TEXT")
        connection.commit()
    except sqlite3.OperationalError:
        pass          # column already present from a previous run

    connection.executemany("""
        UPDATE classified
        SET canonical_code = ?, human_title = ?, language = ?,
            publication_date = ?, display_label = ?, folder = ?
        WHERE row_key = ?
    """, updates)
    connection.commit()

    print("\nApplied.\n")
    total = connection.execute("SELECT COUNT(*) FROM classified").fetchone()[0]
    for label, sql in [
        ("code + title", "canonical_code IS NOT NULL AND human_title IS NOT NULL AND human_title != ''"),
        ("code only", "canonical_code IS NOT NULL AND (human_title IS NULL OR human_title = '')"),
        ("title only", "canonical_code IS NULL AND human_title IS NOT NULL AND human_title != ''"),
        ("filename only", "canonical_code IS NULL AND (human_title IS NULL OR human_title = '')"),
    ]:
        count = connection.execute(f"SELECT COUNT(*) FROM classified WHERE {sql}").fetchone()[0]
        print(f"  {label:<16} {count:>7,}  ({100*count/total:.1f}%)")

    dated = connection.execute(
        "SELECT COUNT(*) FROM classified WHERE publication_date IS NOT NULL").fetchone()[0]
    print(f"\n  with a publication date from inside the document: {dated:,}")

    connection.close()


if __name__ == "__main__":
    main()
