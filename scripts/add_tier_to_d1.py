"""
Add a `tier` column to D1's chunks table and populate it from `classified.tier`,
so the Worker can rank primary sources above secondary ones and label them in
citations.

Luca: "Include comments or stakeholder consultation submissions but they
should be secondary sources - tag them as so." chatbot_source already carries
that label locally; this is what gets it into the live index.

Run AFTER upload_chunks_to_d1.py has finished uploading the newly-eligible
passages - the column is added and back-filled for whatever chunk_ids already
exist in D1 at the time this runs, so running it too early would leave the
newest passages untagged.

Usage:
    python scripts/add_tier_to_d1.py --plan
    python scripts/add_tier_to_d1.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"


def tier_by_chunk_id(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    """
    D1's chunks.doc column holds the sha256; chatbot_source is keyed by
    row_key. Join sha256 -> row_key -> tier, then to every chunk_id sharing
    that sha256 - a document's tier applies to all its passages.
    """
    sha_to_tier: dict[str, str] = {}
    # Source changed 2026-08-24 from `chatbot_source` (the curated URL list,
    # 1,892 documents) to `classified.tier`, which `tier_whole_corpus.py` sets
    # for all 24,594 rows. The reranker made that necessary: it scores
    # relevance and cannot judge authority, so every passage it can surface
    # must carry a label saying whose words it is.
    for sha, tier in connection.execute("""
        SELECT DISTINCT d.sha256, c.tier
        FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        WHERE c.tier IS NOT NULL
    """):
        # A blob could theoretically appear with conflicting tiers across rows
        # (rare); primary wins if so, since that is the more specific claim.
        if sha not in sha_to_tier or tier == "primary":
            sha_to_tier[sha] = tier

    rows = []
    for chunk_id, sha in connection.execute("SELECT chunk_id, sha256 FROM chunks"):
        tier = sha_to_tier.get(sha, "primary")   # Sessions documents default primary
        rows.append((chunk_id, tier))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    updates = tier_by_chunk_id(connection)
    connection.close()

    from collections import Counter
    counts = Counter(t for _, t in updates)
    print(f"{len(updates):,} local chunks would be tagged:")
    for tier, n in counts.most_common():
        print(f"  {tier:12} {n:>7,}")

    if not args.apply:
        return

    d1.refresh_token()
    print("\nadding column (safe to re-run - ignores 'duplicate column')...")
    result = d1.query("ALTER TABLE chunks ADD COLUMN tier TEXT DEFAULT 'primary'")
    if not result.get("success") and "duplicate column" not in str(
            result.get("errors", "")).lower():
        print("  ", result.get("errors"))

    print("checking which chunk_ids are actually present in D1...")
    present = set()
    for start in range(0, len(updates), 400):
        batch = [c for c, _ in updates[start:start + 400]]
        placeholders = ",".join(d1.escape(c) for c in batch)
        result = d1.query(f"SELECT chunk_id FROM chunks WHERE chunk_id IN ({placeholders})")
        try:
            present.update(r["chunk_id"] for r in result["result"][0]["results"])
        except (KeyError, IndexError, TypeError):
            pass
    to_update = [(c, t) for c, t in updates if c in present]
    print(f"  {len(to_update):,} of {len(updates):,} are present in D1 right now")

    from tqdm import tqdm
    secondary_ids = [c for c, t in to_update if t == "secondary"]
    print(f"\nsetting tier='secondary' on {len(secondary_ids):,} chunks "
          f"(everything else stays the 'primary' default)...")
    updated = 0
    progress = tqdm(total=len(secondary_ids), unit="row", ncols=80)
    for start in range(0, len(secondary_ids), 200):
        batch = secondary_ids[start:start + 200]
        placeholders = ",".join(d1.escape(c) for c in batch)
        result = d1.query(
            f"UPDATE chunks SET tier = 'secondary' WHERE chunk_id IN ({placeholders})")
        if result.get("success"):
            updated += len(batch)
        else:
            tqdm.write(f"  failed: {str(result.get('errors'))[:140]}")
        progress.update(len(batch))
    progress.close()
    print(f"\nupdated {updated:,} chunks to tier='secondary'")


if __name__ == "__main__":
    main()
