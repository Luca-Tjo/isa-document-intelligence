"""
Find documents that are the SAME CONTENT under different files, and collapse
them to one.

WHY SHA-256 ALONE IS NOT ENOUGH
--------------------------------
Byte-identical re-uploads are already known: 3,799 blobs have more than one
`classified` row, 4,537 excess rows in total. Collapsing those alone fixed
ISBA/1/A/1 through /A/6 appearing in two folders at once — each re-upload has a
different URL, so only one matched a live ISA session page and the pipeline
proposed two different folders for what is one document.

Luca caught a harder case: four rows titled "Environmental DNA Studies..." with
THREE different sha256 values. Checked properly — not just by title, per his
correction — the extracted text is 96.6% identical by word overlap; the
remaining difference is punctuation attached to word boundaries and PDF
column-reflow order, not content. Same document, re-exported or re-compressed
into a different file. Luca: "this probably happens for many other cases and
documents throughout the corpus" — right, and it is not guessed at here: 595
(code, language) groups and 700 uncoded title groups have more than one distinct
file, checked directly against the database.

WHY THIS IS BOUNDED, NOT AN ALL-PAIRS SCAN
--------------------------------------------
Comparing every document against every other is ~400 million pairs and would
also risk merging unrelated documents that happen to share vocabulary. Instead,
only documents that ALREADY share strong evidence of being the same thing are
compared: the same (code, language), or an identical title with no code. That
keeps the candidate set to about 1,300 groups, and a merge still requires
verified text overlap above threshold — sharing a title is not enough by itself.

THE THRESHOLD
--------------
0.85 word-overlap (Jaccard-style, on words of 4+ characters). Measured directly
on the eDNA case at 0.966 before this script existed, so 0.85 leaves real
margin rather than being tuned to just pass its own test case.

Usage:
    python scripts/dedupe_content.py --plan
    python scripts/dedupe_content.py --apply
"""

from __future__ import annotations

import argparse
import collections
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

THRESHOLD = 0.85
WORD = re.compile(r"[a-z]{4,}")

# Preference order when several files turn out to be the same content: a file
# whose URL matches ISA's own live session page is the most authoritative
# choice to keep, then the catalogue join, then everything else.
SOURCE_RANK = {"session_page": 0, "catalogue": 1, "catalogue_titled": 2,
              "filename_code": 3, "family_rule": 4, "dr_thread": 5,
              "session_series": 6, "unclassified": 7}


def word_set(text: str) -> collections.Counter:
    return collections.Counter(m.group(0) for m in WORD.finditer((text or "").lower()))


def overlap(a: collections.Counter, b: collections.Counter) -> float:
    if not a or not b:
        return 0.0
    shared = sum((a & b).values())
    total = sum((a | b).values())
    return shared / total if total else 0.0


def text_for(connection: sqlite3.Connection, sha: str) -> str:
    rows = connection.execute(
        "SELECT text FROM pages WHERE sha256 = ? ORDER BY page_no", (sha,)).fetchall()
    return " ".join(r[0] or "" for r in rows)


def candidate_groups(connection: sqlite3.Connection) -> list[list[str]]:
    """Groups of sha256 values worth comparing to each other."""
    groups = []

    for (code, language) in connection.execute("""
        SELECT canonical_code, language FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        WHERE canonical_code IS NOT NULL AND canonical_code != ''
        GROUP BY canonical_code, language
        HAVING COUNT(DISTINCT d.sha256) > 1
    """):
        shas = [r[0] for r in connection.execute("""
            SELECT DISTINCT d.sha256 FROM classified c
            JOIN downloads d ON d.row_key = c.row_key
            WHERE canonical_code = ? AND language = ?""", (code, language))]
        groups.append(shas)

    for (title,) in connection.execute("""
        SELECT LOWER(TRIM(COALESCE(human_title, title))) t
        FROM classified c JOIN downloads d ON d.row_key = c.row_key
        WHERE (canonical_code IS NULL OR canonical_code = '')
          AND COALESCE(human_title, title) IS NOT NULL
          AND LENGTH(COALESCE(human_title, title)) > 15
        GROUP BY t HAVING COUNT(DISTINCT d.sha256) > 1
    """):
        shas = [r[0] for r in connection.execute("""
            SELECT DISTINCT d.sha256 FROM classified c
            JOIN downloads d ON d.row_key = c.row_key
            WHERE LOWER(TRIM(COALESCE(c.human_title, c.title))) = ?
              AND (c.canonical_code IS NULL OR c.canonical_code = '')""", (title,))]
        groups.append(shas)

    return groups


def best_row_for(connection: sqlite3.Connection, sha: str) -> tuple:
    """The most authoritative classified row for a blob, used to pick the
    canonical file when several turn out to be duplicates."""
    rows = connection.execute("""
        SELECT c.row_key, c.identity_source FROM classified c
        JOIN downloads d ON d.row_key = c.row_key WHERE d.sha256 = ?""", (sha,)).fetchall()
    rows.sort(key=lambda r: SOURCE_RANK.get(r[1], 9))
    return rows[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)

    groups = candidate_groups(connection)
    print(f"{len(groups):,} candidate groups to check for real content overlap\n")

    texts: dict[str, collections.Counter] = {}
    merges: list[tuple[str, str, float]] = []   # (duplicate_sha, canonical_sha, score)

    for shas in groups:
        for sha in shas:
            if sha not in texts:
                texts[sha] = word_set(text_for(connection, sha))

        # Union-find by threshold: compare all pairs within the small group
        # (each group has only a handful of files) and cluster anything that
        # overlaps enough with anything already in a cluster.
        clusters: list[list[str]] = []
        for sha in shas:
            placed = False
            for cluster in clusters:
                if any(overlap(texts[sha], texts[member]) >= THRESHOLD
                       for member in cluster):
                    cluster.append(sha)
                    placed = True
                    break
            if not placed:
                clusters.append([sha])

        for cluster in clusters:
            if len(cluster) < 2:
                continue
            ranked = sorted(cluster, key=lambda s: SOURCE_RANK.get(
                best_row_for(connection, s)[1], 9))
            canonical = ranked[0]
            for dup in ranked[1:]:
                merges.append((dup, canonical, overlap(texts[dup], texts[canonical])))

    print(f"content-duplicate files found: {len(merges):,}")
    if merges:
        print("\nsample:")
        for dup, canon, score in merges[:15]:
            print(f"   {dup[:12]} -> {canon[:12]}  overlap={score:.3f}")

    if args.apply:
        connection.execute("""CREATE TABLE IF NOT EXISTS content_duplicate (
            sha256 TEXT PRIMARY KEY, canonical_sha256 TEXT NOT NULL,
            overlap REAL)""")
        connection.executemany(
            "INSERT OR REPLACE INTO content_duplicate VALUES (?,?,?)", merges)
        connection.commit()
        print(f"\nwrote {len(merges):,} rows to content_duplicate")

    connection.close()


if __name__ == "__main__":
    main()
