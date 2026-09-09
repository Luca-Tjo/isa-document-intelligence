"""
PLAN-ONLY analysis of (code, page, language) groups that span multiple
distinct source files - a corpus bug found while validating contextual
retrieval: 2,159 such groups (9,355 chunks) remaining AFTER
fix_citation_codes.py's citation-vs-identity fix, so this is a genuinely
different root cause, not an overlap with that script.

This script only READS from D1 and writes a plan to a local JSON file. It
makes NO changes to D1. Applying the plan is a deliberately separate step
(not included here) that needs a human look at the plan first - bulk
deletes/updates driven by an automated similarity heuristic should not run
unattended.

TWO DIFFERENT THINGS CAN PRODUCE THE SAME SYMPTOM
--------------------------------------------------
1. NEAR-DUPLICATE: the same real document, uploaded under two different
   sha256 (a genuine re-upload, or two near-identical exports of the same
   PDF). The fix would be to keep one file's chunks and drop the other's -
   the content is redundant, not additional information.

2. GENUINE COLLISION: two REAL, DIFFERENT documents that happen to carry
   the same code - most commonly an informal "Friends of the President" or
   working-group proposal that got matched to a nearby official CRP number
   it does not actually own (spot-checked: "Friends of the President
   Proposal for Draft Regulation 44ter" sharing ISBA/28/C/CRP.4 with the
   real CRP.4). The fix here would NOT be to drop content - it would be to
   strip the code from whichever file's own text does not actually show
   that code as ITS OWN header, the same position-based check
   recognize_st_codes.py uses (a real header is near the top of page 1; a
   code merely inherited from elsewhere is not). The file's TEXT would stay
   in the corpus; it would just stop falsely claiming an identity that is
   not its own.

CLASSIFICATION
---------------
For each group, compare every pair of source files' text on that page with
difflib. High similarity (>= SIMILARITY_THRESHOLD) = near-duplicate
(case 1). Low similarity = genuine collision (case 2), further checked
against MAX_HEADER_POS to see which file (if any) actually owns the code.
A group that cannot be classified confidently (mixed similarity, or NO file
in it has the code near its own header) is left unresolved and reported,
not guessed at.

Usage:
    python scripts/dedupe_same_code_docs.py --plan
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PLAN_PATH = ROOT / "data" / "dedupe_same_code_plan.json"

SIMILARITY_THRESHOLD = 0.75
MAX_HEADER_POS = 300


def fetch_conflict_groups() -> list[tuple[str, int, str]]:
    result = d1.query(
        """
        SELECT code, page, language FROM chunks WHERE code IS NOT NULL
        GROUP BY code, page, language HAVING COUNT(DISTINCT doc) > 1
        ORDER BY code, page, language
        """,
    )
    rows = result["result"][0]["results"]
    return [(r["code"], r["page"], r["language"]) for r in rows]


def fetch_group_chunks(code: str, page: int, language: str) -> list[dict]:
    result = d1.query(
        "SELECT chunk_id, doc, text FROM chunks WHERE code = ? AND page = ? AND language = ?",
        [code, page, language],
    )
    return result["result"][0]["results"] if result.get("success") else []


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a[:1500], b[:1500]).ratio()


def header_position(text: str, code: str) -> int:
    """Where (if at all) this code appears in this text - used as a proxy
    for 'is this the document's OWN header symbol'. Mirrors the position
    check in recognize_st_codes.py's own fix."""
    idx = (text or "").find(code)
    if idx < 0:
        tail = code.split("/")[-1]
        idx = (text or "").find(tail)
    return idx


def build_plan() -> dict:
    groups = fetch_conflict_groups()
    print(f"{len(groups):,} conflict groups to classify")

    plan = {"drop_docs": [], "strip_code": [], "unresolved": []}

    for i, (code, page, language) in enumerate(groups):
        if i % 200 == 0:
            print(f"  {i}/{len(groups)}", end="\r")
        rows = fetch_group_chunks(code, page, language)
        by_doc: dict[str, list[dict]] = {}
        for r in rows:
            by_doc.setdefault(r["doc"], []).append(r)
        docs = list(by_doc.keys())
        if len(docs) < 2:
            continue

        sample_text = {doc: by_doc[doc][0]["text"] or "" for doc in docs}

        sims = []
        for a in range(len(docs)):
            for b in range(a + 1, len(docs)):
                sims.append(similarity(sample_text[docs[a]], sample_text[docs[b]]))
        max_sim = max(sims) if sims else 0
        min_sim = min(sims) if sims else 0

        if max_sim >= SIMILARITY_THRESHOLD and min_sim >= SIMILARITY_THRESHOLD:
            positions = {doc: header_position(sample_text[doc], code) for doc in docs}
            found = {d_: p for d_, p in positions.items() if p >= 0}
            keeper = min(found, key=found.get) if found else docs[0]
            plan["drop_docs"].append({
                "code": code, "page": page, "language": language,
                "keeper": keeper, "drop": [d for d in docs if d != keeper],
                "similarity": round(min_sim, 3),
            })
        elif max_sim < SIMILARITY_THRESHOLD:
            any_owner = False
            to_strip = []
            for doc in docs:
                pos = header_position(sample_text[doc], code)
                if 0 <= pos <= MAX_HEADER_POS:
                    any_owner = True
                else:
                    to_strip.append(doc)
            if any_owner and to_strip:
                plan["strip_code"].append({
                    "code": code, "page": page, "language": language,
                    "strip_from": to_strip, "similarity": round(max_sim, 3),
                })
            else:
                plan["unresolved"].append({"code": code, "page": page, "language": language,
                                            "docs": docs, "max_sim": round(max_sim, 3),
                                            "min_sim": round(min_sim, 3), "reason": "no clear owner"})
        else:
            plan["unresolved"].append({"code": code, "page": page, "language": language,
                                        "docs": docs, "max_sim": round(max_sim, 3),
                                        "min_sim": round(min_sim, 3), "reason": "mixed similarity"})

    print()
    return plan


def apply_plan() -> None:
    """
    Conservative per-page approach, per Luca's explicit direction: a
    near-duplicate DROP removes only the chunks for the exact
    (code, page, language) group that was actually compared and found
    near-identical - never the rest of that document's pages, which were
    never checked and might genuinely differ.

    A collision STRIP is different in kind, not just degree: `code` is a
    document-level identity, not a per-page fact, so leaving a document
    half-coded and half-not would be a new, self-inflicted inconsistency.
    Once a document is confirmed not to own a code on the page checked, the
    code is cleared from ALL of that document's chunks carrying it.
    """
    if not PLAN_PATH.exists():
        sys.exit("Run --plan first.")
    plan = json.loads(PLAN_PATH.read_text(encoding="utf-8"))

    drop_ops = [
        (g["code"], g["page"], g["language"], doc)
        for g in plan["drop_docs"] for doc in g["drop"]
    ]
    print(f"dropping {len(drop_ops):,} (doc, code, page, language) chunk groups "
          f"(near-duplicate copies - only the checked page, not the whole document)...")
    for i, (code, page, language, doc) in enumerate(drop_ops):
        result = d1.query(
            "SELECT chunk_id FROM chunks WHERE doc = ? AND code = ? AND page = ? AND language = ?",
            [doc, code, page, language])
        chunk_ids = [r["chunk_id"] for r in result["result"][0]["results"]] if result.get("success") else []
        if chunk_ids:
            values = ",".join(d1.escape(c) for c in chunk_ids)
            d1.query(f"DELETE FROM chunks WHERE chunk_id IN ({values})")
            d1.query(f"DELETE FROM chunks_fts WHERE chunk_id IN ({values})")
        if i % 50 == 0:
            print(f"  {i}/{len(drop_ops)}", end="\r")
    print()

    strip_docs = sorted({doc for g in plan["strip_code"] for doc in g["strip_from"]})
    # Each doc may appear under more than one code across different pages in
    # the plan (rare, but possible) - collect the actual code(s) to clear
    # per doc rather than assume one.
    codes_by_doc: dict[str, set[str]] = {}
    for g in plan["strip_code"]:
        for doc in g["strip_from"]:
            codes_by_doc.setdefault(doc, set()).add(g["code"])

    print(f"stripping the wrong code from {len(strip_docs):,} documents "
          f"(all pages, content kept)...")
    for i, doc in enumerate(strip_docs):
        for code in codes_by_doc[doc]:
            d1.query("UPDATE chunks SET code = NULL WHERE doc = ? AND code = ?", [doc, code])
        if i % 50 == 0:
            print(f"  {i}/{len(strip_docs)}", end="\r")
    print(f"\ndone: dropped {len(drop_ops):,} duplicate-page chunk groups, "
          f"stripped code on {len(strip_docs):,} documents")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    d1.refresh_token()

    if args.apply:
        apply_plan()
        return

    if not args.plan:
        print("Use --plan (read-only analysis) or --apply (after reviewing the plan).")
        return

    plan = build_plan()
    PLAN_PATH.write_text(json.dumps(plan, indent=2), encoding="utf-8")

    drop_doc_count = sum(len(g["drop"]) for g in plan["drop_docs"])
    print(f"\nnear-duplicate: {len(plan['drop_docs']):,} groups, "
          f"{drop_doc_count:,} document-copies would be dropped (kept the earliest/best-headered copy)")
    print(f"genuine collision: {len(plan['strip_code']):,} groups where a code would be "
          f"stripped from a file that isn't its own owner (content kept, just uncoded)")
    print(f"unresolved (left alone): {len(plan['unresolved']):,} groups")
    print(f"\nwrote plan to {PLAN_PATH} for review")


if __name__ == "__main__":
    main()
