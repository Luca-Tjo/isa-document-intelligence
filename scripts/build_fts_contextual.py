"""
Build chunks_fts_contextual - the keyword-search half of contextual
retrieval that never got built alongside the Vectorize index.

WHY THIS WAS MISSING
---------------------
build_contextual_index_full.py fixed semantic search (the Vectorize index)
but keyword/FTS search kept running against the ORIGINAL chunks_fts table -
plain text, no organ/session/role identity baked in. Several of the real
test questions that night were actually rescued by keyword search alone
(literal words like "Assembly" or "Finance Committee" matching), which
means the keyword half was quietly carrying real weight while still having
the exact blind spot semantic search did. This finishes the job.

ISOLATION
---------
Builds a NEW FTS5 virtual table, chunks_fts_contextual, alongside the
existing chunks_fts - never modifies or drops the original. Reads from the
CURRENT (already deduped/cleaned) `chunks` table, so this is naturally free
of the orphaned-row issue the Vectorize index still carries from that
cleanup. Switching src/index.js's two query sites (keywordSearch,
sessionAnchorSearch) to the new table name is a small, separate, reviewable
diff - not done automatically by this script.

Usage:
    python scripts/build_fts_contextual.py --build
    python scripts/build_fts_contextual.py --status
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402

ORGAN_NAMES = {
    "A": "the Assembly", "C": "the Council",
    "LTC": "the Legal and Technical Commission", "FC": "the Finance Committee",
}


def organ_from_code(code):
    if not code:
        return None, None
    parts = code.split("/")
    if len(parts) >= 3 and parts[1] in ORGAN_NAMES:
        return parts[1], parts[0] if parts[0].isdigit() else None
    if len(parts) >= 3 and parts[2] in ORGAN_NAMES:
        return parts[2], parts[1] if parts[1].isdigit() else None
    return None, None


def is_internal_st_code(code):
    return bool(code and re.match(r"ISBA/ST/(SGB|AI|IC)/", code))


def document_role(label, folder):
    if folder == "Website":
        return "narrative"
    l = (label or "").lower()
    if re.search(r"\bdecision of the (council|assembly)\b", l):
        return "decision"
    if re.search(
        r"\breport of the secretary-general\b|\bannual report\b|"
        r"\bstatement of the president\b|\bworkshop\b|"
        r"\brecommendations of the legal and technical commission\b", l,
    ):
        return "narrative"
    if re.search(
        r"\bprovisional agenda\b|\bannotations to the (provisional )?agenda\b|"
        r"\blist of participants\b", l,
    ):
        return "procedural"
    return "neutral"


def category_for(label, folder, tier):
    if folder == "Website":
        return "ISA website"
    l = (label or "").lower()
    if tier != "secondary":
        if "technical stud" in l:
            return "Technical Study"
        return "ISA official document"
    if "technical stud" in l:
        return "Technical Study"
    if "workshop" in l:
        return "Workshop material"
    if "environmental impact statement" in l or re.search(r"\beis\b", l):
        return "Environmental Impact Statement"
    if "statement of" in l:
        return "Statement"
    return "External / stakeholder source"


def build_prefix(code, label, folder, tier, pubdate):
    role = document_role(label, folder)
    category = category_for(label, folder, tier)
    title = (label or "").split("–", 1)[-1].strip() or label or code or "an untitled passage"
    date_phrase = f", dated {pubdate}" if pubdate else ""

    if folder == "Website":
        return f'This passage is from the ISA website page "{title}"{date_phrase}.'

    organ_code, session = organ_from_code(code)
    if organ_code and organ_code in ORGAN_NAMES and session:
        organ_phrase = (f"of {ORGAN_NAMES[organ_code]} of the International "
                         f"Seabed Authority at its {session}th session")
    elif is_internal_st_code(code):
        organ_phrase = "an internal Secretariat administrative instrument of the International Seabed Authority"
    else:
        organ_phrase = "of the International Seabed Authority"

    role_phrase = {"decision": "a decision", "narrative": "a narrative or reporting document",
                   "procedural": "a procedural document", "neutral": "a document"}[role]
    identity = f"{code} (“{title}”)" if code else f'"{title}"'
    return f"This passage is from {identity}, {role_phrase} ({category}) {organ_phrase}{date_phrase}."


def fetch_all_chunks() -> list[dict]:
    all_rows: list[dict] = []
    last_id = ""
    PAGE = 5000
    while True:
        result = d1.query(
            "SELECT chunk_id, code, label, folder, tier, pubdate, text "
            "FROM chunks WHERE chunk_id > ? ORDER BY chunk_id LIMIT ?",
            [last_id, PAGE])
        if not result.get("success"):
            raise RuntimeError(f"D1 query failed: {result.get('errors')}")
        rows = result["result"][0]["results"]
        if not rows:
            break
        all_rows.extend(rows)
        last_id = rows[-1]["chunk_id"]
        if len(rows) < PAGE:
            break
    return all_rows


def do_status():
    n = d1.scalar("SELECT COUNT(*) FROM chunks_fts_contextual")
    total = d1.scalar("SELECT COUNT(*) FROM chunks")
    print(f"chunks_fts_contextual: {n if n is not None else 0:,} / {total:,} chunks" if n is not None
          else f"chunks_fts_contextual does not exist yet ({total:,} chunks in chunks)")


def do_build():
    print("creating chunks_fts_contextual (if not already present)...")
    d1.query("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts_contextual USING fts5(chunk_id UNINDEXED, text)")

    already = set()
    result = d1.query("SELECT chunk_id FROM chunks_fts_contextual")
    if result.get("success"):
        already = {r["chunk_id"] for r in result["result"][0]["results"]}
    print(f"{len(already):,} chunk_ids already indexed (resuming)")

    rows = fetch_all_chunks()
    rows = [r for r in rows if r["chunk_id"] not in already]
    print(f"{len(rows):,} chunks to insert")

    tuples = []
    for r in rows:
        prefix = build_prefix(r["code"], r["label"], r["folder"], r["tier"], r["pubdate"])
        tuples.append((r["chunk_id"], f"{prefix} {r['text'] or ''}"))

    progress = [0]

    def on_batch(batch):
        progress[0] += len(batch)
        print(f"  {progress[0]:,}/{len(tuples):,}", end="\r")

    # d1.py's insert_many already solved this exact class of failure -
    # "statement too long: SQLITE_TOOBIG" on a naive fixed-size batch (this
    # script's first attempt hit it on every single batch at 100 rows) - by
    # sizing batches to an actual character budget and splitting on
    # rejection rather than guessing a row count that happens to fit.
    inserted, failed, errors = d1.insert_many(
        "chunks_fts_contextual", ["chunk_id", "text"], tuples, on_batch=on_batch)
    print(f"\ndone: {inserted:,} inserted, {failed:,} failed")
    for e in errors:
        print("  error:", e)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    d1.refresh_token()
    if args.build:
        do_build()
    elif args.status:
        do_status()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
