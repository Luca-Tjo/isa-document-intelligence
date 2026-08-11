"""
Detect each document's language from its extracted text.

WHY NOT FILENAMES
-----------------
4,932 files (20%) carry no language marker in their name — "isba-16a-12rev1"
says nothing. In the browser they showed as "PDF PDF PDF" instead of
"English French Spanish", which makes language versions impossible to tell apart.

We already have 54 million words of extracted text, so the language can simply
be read off the content. No API, no cost.

HOW
---
Script first: Cyrillic, Arabic and CJK characters identify Russian, Arabic and
Chinese unambiguously. Latin script then needs distinguishing between English,
French and Spanish, done by scoring the commonest function words of each — these
are frequent enough that a few hundred words of text settles it decisively.

Usage:
    python scripts/detect_language.py            # measure
    python scripts/detect_language.py --apply    # write results
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# Scripts that identify a language on sight.
SCRIPTS = [
    ("ru", re.compile(r"[Ѐ-ӿ]")),        # Cyrillic
    ("ar", re.compile(r"[؀-ۿݐ-ݿ]")),
    ("ch", re.compile(r"[一-鿿㐀-䶿]")),
]

# Function words: extremely common within their language, rare outside it.
MARKERS = {
    "en": {"the", "of", "and", "to", "in", "that", "shall", "for", "with",
           "authority", "council", "session", "report", "which", "been"},
    "fr": {"le", "la", "les", "de", "des", "du", "et", "que", "pour", "dans",
           "autorité", "conseil", "session", "rapport", "sur", "par", "une"},
    "es": {"el", "la", "los", "las", "de", "del", "y", "que", "para", "en",
           "autoridad", "consejo", "período", "informe", "por", "con", "una"},
}

WORD = re.compile(r"[a-zà-öø-ÿ']+", re.IGNORECASE)


def detect(text: str) -> tuple[str | None, float]:
    """Return (language, confidence 0-1)."""
    if not text or len(text) < 60:
        return None, 0.0

    sample = text[:6000]

    # Non-Latin scripts are decisive if present in any quantity.
    length = max(len(sample), 1)
    for language, pattern in SCRIPTS:
        hits = len(pattern.findall(sample))
        if hits > length * 0.05:
            return language, min(0.99, 0.6 + hits / length)

    words = [w.lower() for w in WORD.findall(sample)]
    if len(words) < 25:
        return None, 0.0

    counts = Counter(words)
    scores = {
        language: sum(counts[m] for m in markers)
        for language, markers in MARKERS.items()
    }
    total = sum(scores.values())
    if total < 8:
        return None, 0.0

    best = max(scores, key=scores.get)
    confidence = scores[best] / total
    # A clear winner, not a near-tie.
    return (best, confidence) if confidence > 0.45 else (None, confidence)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)

    rows = connection.execute("""
        SELECT c.row_key, c.language, c.language_conf, p.text
        FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        JOIN pages p     ON p.sha256 = d.sha256 AND p.page_no = 1
        WHERE c.folder != '_Excluded'
    """).fetchall()

    filled = corrected = unchanged = undetected = 0
    conflicts = []
    updates = []

    for row_key, existing, confidence, text in rows:
        detected, score = detect(text or "")
        if not detected:
            undetected += 1
            continue

        if existing is None:
            filled += 1
            updates.append((detected, round(score, 2), row_key))
        elif existing != detected:
            # Trust the text over a low-confidence filename guess.
            if (confidence or 0) < 0.9:
                corrected += 1
                updates.append((detected, round(score, 2), row_key))
                if len(conflicts) < 6:
                    conflicts.append((existing, detected, round(score, 2)))
            else:
                unchanged += 1
        else:
            unchanged += 1

    print(f"Documents examined: {len(rows):,}\n")
    print(f"  language was missing, now filled  {filled:>6,}")
    print(f"  filename guess corrected by text  {corrected:>6,}")
    print(f"  already agreed                    {unchanged:>6,}")
    print(f"  could not detect                  {undetected:>6,}")

    if conflicts:
        print("\n  examples of corrections (was -> now, confidence):")
        for was, now, score in conflicts:
            print(f"    {was} -> {now}  ({score})")

    if args.apply:
        connection.executemany(
            "UPDATE classified SET language = ?, language_conf = ? WHERE row_key = ?",
            updates)
        connection.commit()

        # Fill remaining gaps by elimination. ISA issues documents in all six UN
        # languages, so where five are known within one document and exactly one
        # file is unlabelled, the sixth is determined. Arabic is the usual
        # casualty: its script frequently fails to extract from older PDFs.
        by_elimination = []
        for code, in connection.execute("""
            SELECT canonical_code FROM classified
            WHERE canonical_code IS NOT NULL GROUP BY canonical_code
            HAVING SUM(language IS NULL) = 1 AND COUNT(DISTINCT language) = 5
        """):
            known = {row[0] for row in connection.execute(
                "SELECT DISTINCT language FROM classified "
                "WHERE canonical_code = ? AND language IS NOT NULL", (code,))}
            missing = {"en", "fr", "es", "ru", "ar", "ch"} - known
            if len(missing) != 1:
                continue
            language = missing.pop()
            for row_key, in connection.execute(
                "SELECT row_key FROM classified WHERE canonical_code = ? AND language IS NULL",
                (code,)
            ):
                by_elimination.append((language, 0.85, row_key))

        if by_elimination:
            connection.executemany(
                "UPDATE classified SET language = ?, language_conf = ? WHERE row_key = ?",
                by_elimination)
            connection.commit()
            print(f"  plus {len(by_elimination):,} filled by elimination "
                  f"within complete six-language documents")
        remaining = connection.execute(
            "SELECT COUNT(*) FROM classified WHERE language IS NULL AND folder != '_Excluded'"
        ).fetchone()[0]
        total = connection.execute(
            "SELECT COUNT(*) FROM classified WHERE folder != '_Excluded'").fetchone()[0]
        print(f"\nApplied {len(updates):,} updates.")
        print(f"Language now known for {total-remaining:,} of {total:,} "
              f"({100*(total-remaining)/total:.1f}%)")
    else:
        print("\nMeasurement only — pass --apply to write these.")

    connection.close()


if __name__ == "__main__":
    main()
