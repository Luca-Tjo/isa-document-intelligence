"""
Measure two data-quality issues spotted in search results.

1. MISFILED OFFICIAL DOCUMENTS
   Documents carrying a canonical ISBA code should sit in the session hierarchy.
   Any that landed elsewhere were routed by a filename family rule that fired
   before the code was considered.

2. RUN-TOGETHER TEXT
   Some PDFs extract as "ContractArea for the entire duration" — spaces lost
   between words. Embeddings tolerate it, but keyword search will miss those
   passages and citation excerpts read badly.

Usage: python scripts/diagnose_quality.py
"""

import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
connection = sqlite3.connect(f"file:{ROOT/'data'/'metadata.sqlite'}?mode=ro", uri=True)

print("=" * 74)
print("1. OFFICIAL DOCUMENTS FILED OUTSIDE THE SESSION HIERARCHY")
print("=" * 74)

total_coded = connection.execute(
    "SELECT COUNT(*) FROM classified WHERE canonical_code IS NOT NULL").fetchone()[0]
misfiled = connection.execute("""
    SELECT COUNT(*) FROM classified
    WHERE canonical_code IS NOT NULL AND folder NOT LIKE 'Sessions/%'
""").fetchone()[0]

print(f"\nDocuments with a canonical ISBA code : {total_coded:,}")
print(f"  filed outside Sessions/            : {misfiled:,} "
      f"({100*misfiled/max(total_coded,1):.1f}%)")

print("\nWhere they went instead:")
for folder, count in connection.execute("""
    SELECT folder, COUNT(*) FROM classified
    WHERE canonical_code IS NOT NULL AND folder NOT LIKE 'Sessions/%'
    GROUP BY folder ORDER BY COUNT(*) DESC LIMIT 12
"""):
    print(f"  {folder:<40} {count:>6,}")

print("\nExamples (code, where it is, original filename):")
for code, folder, title in connection.execute("""
    SELECT canonical_code, folder, title FROM classified
    WHERE canonical_code IS NOT NULL AND folder NOT LIKE 'Sessions/%'
    ORDER BY RANDOM() LIMIT 10
"""):
    print(f"  {code:<22} -> {folder:<32} {title[:34]}")

# Which rule diverted them?
print("\nHow those documents were identified:")
for source, count in connection.execute("""
    SELECT identity_source, COUNT(*) FROM classified
    WHERE canonical_code IS NOT NULL AND folder NOT LIKE 'Sessions/%'
    GROUP BY identity_source ORDER BY COUNT(*) DESC
"""):
    print(f"  {source:<24} {count:>6,}")

print()
print("=" * 74)
print("2. RUN-TOGETHER TEXT")
print("=" * 74)

# A word of 25+ characters containing an internal capital is almost always
# several words fused: "ContractArea", "TheAuthority,inconsultationwith".
FUSED = re.compile(r"\b[a-z]{3,}[A-Z][a-zA-Z]{6,}")
LONG_TOKEN = re.compile(r"\S{30,}")

sample = connection.execute(
    "SELECT chunk_id, text FROM chunks ORDER BY RANDOM() LIMIT 4000").fetchall()

affected = 0
severe = 0
per_doc = Counter()
for chunk_id, text in sample:
    fused = len(FUSED.findall(text))
    long_tokens = len(LONG_TOKEN.findall(text))
    words = max(len(text.split()), 1)
    if fused >= 3 or long_tokens >= 3:
        affected += 1
        per_doc[chunk_id.split(":")[0]] += 1
        # "Severe" = a large share of the passage is fused.
        if (fused + long_tokens) / words > 0.10:
            severe += 1

print(f"\nSampled {len(sample):,} passages:")
print(f"  showing fused words   {affected:>6,}  ({100*affected/len(sample):.1f}%)")
print(f"  badly affected        {severe:>6,}  ({100*severe/len(sample):.1f}%)")
print(f"  distinct documents    {len(per_doc):>6,}")

print("\nWorst examples:")
shown = 0
for chunk_id, text in sample:
    if len(FUSED.findall(text)) >= 6:
        snippet = " ".join(text.split())[:150]
        print(f"  {snippet}...")
        shown += 1
        if shown >= 4:
            break

print(f"\nProjected across all 183,110 passages: "
      f"~{int(183110*affected/len(sample)):,} affected, "
      f"~{int(183110*severe/len(sample)):,} badly so")

connection.close()
