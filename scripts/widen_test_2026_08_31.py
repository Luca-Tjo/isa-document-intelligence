"""
The 2026-08-31 A/B test: what if the chatbot could draw on EVERY document,
not just the curated-scope 11,864, still keeping English as the primary
language and a translation quotable only where no English version exists?

WHY A SEPARATE COLUMN, NOT REUSING chatbot_language_ok
-------------------------------------------------------
apply_language_rule.py only ever evaluated redundancy across the IN-SCOPE
11,864 documents (`WHERE chatbot_eligible = 1`) — everything outside that was
blanket-set to `chatbot_language_ok = 0`, not actually judged. Widening scope
properly means re-running the SAME redundancy test across the FULL corpus,
because a document that looked redundant against the narrow scope might be
the only English copy once the wider set is considered, and vice versa.

Writing that into `chatbot_language_ok` would destroy the narrow
configuration's correctness. It is cheap to recompute (apply_language_rule.py
--apply does it in under a minute), but the point of a widened column is to
let both configurations be queried, compared and reverted without recomputing
anything — this IS an A/B test, and the "A" side needs to stay intact while
"B" is tried live.

`widen_ok` is TRUE for: every English document with chunks, corpus-wide
(no eligibility filter), and every other-language document with chunks that
has no English sibling anywhere in the full corpus (matched by canonical_code
then document_group, same two-step match as the narrow rule — neither field
alone is reliable, see apply_language_rule.py's own docstring).

Usage:
    python scripts/widen_test_2026_08_31.py --plan
    python scripts/widen_test_2026_08_31.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"


def init(connection: sqlite3.Connection) -> None:
    columns = [row[1] for row in connection.execute("PRAGMA table_info(classified)")]
    if "widen_ok" not in columns:
        connection.execute("ALTER TABLE classified ADD COLUMN widen_ok INTEGER")
        connection.commit()


def english_siblings_full_corpus(connection: sqlite3.Connection) -> tuple[set, set]:
    """English documents WITH CHUNKS, across the whole corpus — no eligibility filter."""
    codes = {row[0] for row in connection.execute("""
        SELECT DISTINCT cl.canonical_code FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE cl.language = 'en'
          AND cl.canonical_code IS NOT NULL AND cl.canonical_code != ''
          AND EXISTS (SELECT 1 FROM chunks ch WHERE ch.sha256 = d.sha256)""")}
    groups = {row[0] for row in connection.execute("""
        SELECT DISTINCT cl.document_group FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE cl.language = 'en'
          AND cl.document_group IS NOT NULL AND cl.document_group != ''
          AND EXISTS (SELECT 1 FROM chunks ch WHERE ch.sha256 = d.sha256)""")}
    return codes, groups


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH, timeout=60)
    init(connection)
    codes, groups = english_siblings_full_corpus(connection)
    print(f"English documents with chunks, corpus-wide: under "
          f"{len(codes):,} codes and {len(groups):,} document groups\n")

    rows = connection.execute("""
        SELECT cl.row_key, cl.language, cl.canonical_code, cl.document_group
        FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE EXISTS (SELECT 1 FROM chunks ch WHERE ch.sha256 = d.sha256)
    """).fetchall()

    decisions = []
    kept_english = kept_unique = kept_unknown = dropped = 0
    for row_key, language, code, group in rows:
        if not language:
            keep, bucket = 1, "unknown"
        elif language == "en":
            keep, bucket = 1, "english"
        elif (code and code in codes) or (group and group in groups):
            keep, bucket = 0, "dropped"
        else:
            keep, bucket = 1, "unique"
        decisions.append((keep, row_key))
        if bucket == "english": kept_english += 1
        elif bucket == "unique": kept_unique += 1
        elif bucket == "unknown": kept_unknown += 1
        else: dropped += 1

    print(f"documents with chunks, corpus-wide: {len(rows):,}")
    print(f"  kept, English             : {kept_english:,}")
    print(f"  kept, no English version  : {kept_unique:,}")
    print(f"  kept, language unknown    : {kept_unknown:,}")
    print(f"  dropped as a translation  : {dropped:,}")

    # A ~20,000-item parameterised IN-list here made SQLite's planner fall back
    # to something close to a linear scan per chunk row and never finished
    # inside a 10-minute test run. A temp table joined on the indexed PK is the
    # same query, answered in well under a second.
    keep_keys = [row_key for keep, row_key in decisions if keep]
    connection.execute("CREATE TEMP TABLE IF NOT EXISTS keep_rowkeys (row_key INTEGER PRIMARY KEY)")
    connection.execute("DELETE FROM keep_rowkeys")
    connection.executemany("INSERT INTO keep_rowkeys VALUES (?)", [(k,) for k in keep_keys])
    passages = connection.execute("""
        SELECT COUNT(DISTINCT ch.chunk_id) FROM chunks ch
        JOIN downloads d ON d.sha256 = ch.sha256
        JOIN keep_rowkeys k ON k.row_key = d.row_key
    """).fetchone()[0]
    print(f"\npassages the WIDENED chatbot would hold: {passages:,}")
    print("(current narrow-scope chatbot holds 63,914)")

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        connection.close()
        return

    connection.executemany(
        "UPDATE classified SET widen_ok = ? WHERE row_key = ?", decisions)
    connection.execute(
        "UPDATE classified SET widen_ok = 0 WHERE widen_ok IS NULL "
        "AND row_key NOT IN (SELECT row_key FROM downloads)")
    connection.commit()
    print("\nApplied to classified.widen_ok.")
    connection.close()


if __name__ == "__main__":
    main()
