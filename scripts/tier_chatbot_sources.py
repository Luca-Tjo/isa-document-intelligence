"""
Tag every curated document primary or secondary, and record which ISA page(s)
vouch for it - the actual mechanism behind Luca's "include comments but tag
them as secondary sources" instruction.

TIER RULE
----------
  primary   content_classification.origin = 'internal' (the Authority's own
            document), OR the file was found on Internal-Documents or
            Legal-Documents (both are explicitly ISA's own record by what the
            page IS, regardless of what `origin` says - kind/origin have
            already proven unreliable more than once this session).
  secondary content_classification.origin = 'external' - a State's comment,
            an NGO submission, a stakeholder consultation response. Still
            chatbot-eligible per Luca's instruction, just ranked and labelled
            as secondary.
  unclassified  no content_classification row yet (25 documents). Left
            unset rather than guessed - see --plan output for the cost of
            closing this gap, which needs approval before it runs.

Usage:
    python scripts/tier_chatbot_sources.py --plan
    python scripts/tier_chatbot_sources.py --apply
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# Pages that ARE, by what they are, the Authority's own official record -
# tier is forced to primary regardless of a possibly-wrong origin guess.
ALWAYS_PRIMARY_PAGES = {"Internal-Documents", "Legal-Documents",
                        "Internal-Documents-2026-08"}


def key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def build(connection: sqlite3.Connection) -> list[tuple]:
    url_to_sha = {key(u): sha for u, sha in
                 connection.execute("SELECT url, sha256 FROM downloads")}
    origin_by_sha = dict(connection.execute(
        "SELECT sha256, origin FROM content_classification WHERE error IS NULL"))

    pages_by_url: dict[str, list[str]] = {}
    for label, url in connection.execute(
            "SELECT DISTINCT page_label, file_url FROM curated_page_documents"):
        pages_by_url.setdefault(key(url), []).append(label)

    rows = []
    for url_key, labels in pages_by_url.items():
        sha = url_to_sha.get(url_key)
        if not sha:
            continue                    # not downloaded (dead link, etc.)

        # EVERY classified row for this content, not just one. `LIMIT 1` here
        # was the bug: a single physical file commonly has more than one
        # classified row (duplicate uploads, re-issues under a different
        # title), and picking only one silently left the others untagged and
        # ineligible. Confirmed on a real case Luca's audit caught -
        # MIT_Financial_Model.pdf has THREE classified rows; only one had
        # ever been tagged, so the chatbot could quote it under one identity
        # but the other two sat excluded despite being the same document.
        row_keys = [r[0] for r in connection.execute(
            "SELECT c.row_key FROM classified c JOIN downloads d "
            "ON d.row_key = c.row_key WHERE d.sha256 = ?", (sha,))]
        if not row_keys:
            continue

        forced_primary = any(label in ALWAYS_PRIMARY_PAGES for label in labels)
        origin = origin_by_sha.get(sha)
        if forced_primary:
            tier = "primary"
        elif origin == "internal":
            tier = "primary"
        elif origin == "external":
            tier = "secondary"
        else:
            tier = None                 # unclassified - not guessed

        label_str = ",".join(sorted(set(labels)))[:200]
        for row_key in row_keys:
            rows.append((row_key, tier, label_str, sha))
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB) if args.apply else f"file:{DB}?mode=ro",
                                 uri=not args.apply, timeout=30)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS chatbot_source (
            row_key INTEGER PRIMARY KEY,
            tier TEXT CHECK (tier IN ('primary','secondary') OR tier IS NULL),
            page_label TEXT,
            added_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")

    rows = build(connection)
    tiers = Counter(t or "unclassified" for _, t, _, _ in rows)
    print(f"{len(rows):,} documents matched to a curated ISA page\n")
    for tier, n in tiers.most_common():
        print(f"  {tier:14} {n:>5,}")

    unclassified = [r for r in rows if r[1] is None]
    if unclassified:
        cost = len(unclassified) * (1702 * 0.152 + 66 * 0.287) / 1e6
        print(f"\n{len(unclassified)} documents have no content_classification "
              f"yet and were left unset rather than guessed.")
        print(f"Cost to classify them: ~${cost:.3f} - needs approval before running.")

    if args.apply:
        connection.executemany(
            "INSERT OR REPLACE INTO chatbot_source (row_key, tier, page_label) "
            "VALUES (?,?,?)",
            [(rk, tier, labels) for rk, tier, labels, _ in rows])
        connection.commit()
        print(f"\nwrote {len(rows):,} rows to chatbot_source")

    connection.close()


if __name__ == "__main__":
    main()
