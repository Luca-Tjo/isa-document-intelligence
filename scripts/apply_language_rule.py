"""
Decide which language version of a document the chatbot may quote.

LUCA'S RULE, 2026-08-24
-----------------------
"keep all individual files regardless of language with english as the primary
file type so include english files plus the unique files from the other
languages"

So: every English file that is in scope stays in scope. A non-English file stays
in scope ONLY if there is no English version of the same document — otherwise it
is a translation of text the chatbot can already quote.

**This changes what the chatbot QUOTES, never what the browser SHOWS.** Luca
asked separately, on 2026-08-13, for every language to be visible when browsing
a document: "for the actual folders and stuff I would want you to present all
the langues for people to use of an indivudal document." Nothing here touches
`classified.folder`, and no file is deleted or hidden.

WHY THIS BEATS RE-EMBEDDING THE ARABIC
--------------------------------------
1,552 of 1,560 Arabic documents already have a searchable English version. The
Arabic passages were stored character-reversed by pdfplumber, and the choice was
to pay to re-extract and re-embed them, or to drop text that duplicates English
the chatbot already holds. Luca chose the second, and it is the better answer
regardless of the reversal: `bge-m3` is multilingual, so a question asked in
Arabic reaches the English passage anyway, and `src/index.js` already collapses
language versions preferring English before citing.

Corpus-wide the redundancy is the same story: 51,134 English passages against
64,106 non-English, of which only 242 documents have no English at all.

WHAT COUNTS AS "THE SAME DOCUMENT"
----------------------------------
Two matches, tried in order, because neither is reliable alone:

* `canonical_code` — the document symbol. Authoritative when present, but ~40%
  of the corpus has no code, and codes have been mis-parsed before
  (`ISBA/22/C/171` is a stray digit on `ISBA/22/C/17`, and the Arabic file under
  the bad code looks English-less when it is not).
* `document_group` — the grouping built for exactly this purpose, which is what
  catches the uncoded files.

An English sibling only counts if it is **itself chatbot-eligible AND actually
has passages**. An English file that is out of scope, or that failed to extract,
cannot answer anything, so dropping its translation would lose the content.

UNKNOWN LANGUAGE IS KEPT
------------------------
A file whose language was never detected is kept in scope. It cannot be shown
to be redundant, and the standing rule on this project is that unclear cases are
kept — a missed opportunity costs more than one extra line. Same reasoning as
the work-authorisation labelling in the job crawler.

Usage:
    python scripts/apply_language_rule.py            # report only
    python scripts/apply_language_rule.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"


def init(connection: sqlite3.Connection) -> None:
    columns = [row[1] for row in connection.execute("PRAGMA table_info(classified)")]
    if "chatbot_language_ok" not in columns:
        connection.execute(
            "ALTER TABLE classified ADD COLUMN chatbot_language_ok INTEGER")
        connection.commit()


def english_siblings(connection: sqlite3.Connection) -> tuple[set, set]:
    """Codes and groups that have a quotable English version."""
    codes = {row[0] for row in connection.execute("""
        SELECT DISTINCT cl.canonical_code FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE cl.language = 'en' AND cl.chatbot_eligible = 1
          AND cl.canonical_code IS NOT NULL AND cl.canonical_code != ''
          AND EXISTS (SELECT 1 FROM chunks ch WHERE ch.sha256 = d.sha256)""")}
    groups = {row[0] for row in connection.execute("""
        SELECT DISTINCT cl.document_group FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        WHERE cl.language = 'en' AND cl.chatbot_eligible = 1
          AND cl.document_group IS NOT NULL AND cl.document_group != ''
          AND EXISTS (SELECT 1 FROM chunks ch WHERE ch.sha256 = d.sha256)""")}
    return codes, groups


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH, timeout=60)
    init(connection)
    codes, groups = english_siblings(connection)
    print(f"English versions quotable under {len(codes):,} codes "
          f"and {len(groups):,} document groups\n")

    rows = connection.execute("""
        SELECT row_key, language, canonical_code, document_group
        FROM classified WHERE chatbot_eligible = 1""").fetchall()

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
        if bucket == "english":  kept_english += 1
        elif bucket == "unique": kept_unique += 1
        elif bucket == "unknown": kept_unknown += 1
        else: dropped += 1

    print(f"in-scope rows examined     : {len(rows):,}")
    print(f"  kept, English            : {kept_english:,}")
    print(f"  kept, no English version : {kept_unique:,}")
    print(f"  kept, language unknown   : {kept_unknown:,}")
    print(f"  dropped as a translation : {dropped:,}")

    keep_keys = {row_key for keep, row_key in decisions if keep}
    passages = connection.execute(f"""
        SELECT COUNT(DISTINCT ch.chunk_id) FROM chunks ch
        WHERE EXISTS (
            SELECT 1 FROM downloads d JOIN classified cl ON cl.row_key = d.row_key
            WHERE d.sha256 = ch.sha256 AND cl.chatbot_eligible = 1
              AND cl.row_key IN ({','.join('?' * len(keep_keys))}))
        """, list(keep_keys)).fetchone()[0] if keep_keys else 0
    print(f"\npassages the chatbot would hold: {passages:,}")

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        connection.close()
        return

    connection.executemany(
        "UPDATE classified SET chatbot_language_ok = ? WHERE row_key = ?", decisions)
    # Out-of-scope rows are marked 0 so the column is never ambiguous: NULL
    # would read as "not yet decided" on a later run.
    connection.execute(
        "UPDATE classified SET chatbot_language_ok = 0 WHERE chatbot_eligible != 1 "
        "OR chatbot_eligible IS NULL")
    connection.commit()
    print("\nApplied to classified.chatbot_language_ok.")
    connection.close()


if __name__ == "__main__":
    main()
