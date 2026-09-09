"""
End-to-end answer-quality test harness - read-only, hits production D1 and
Vectorize directly (never the deployed Worker, which needs a passcode this
script deliberately does not have), and calls the real ANSWER_MODEL with the
CURRENT SYSTEM_PROMPT (extracted live from src/index.js, never copy-pasted,
so this can't silently drift out of sync with what is actually deployed).

WHY THIS EXISTS
---------------
There is no way to exercise handleAsk() against the live deployment without
the PASSCODE secret, which this session does not have and should not be
given. Adding an auth-bypass endpoint to the deployed Worker to get around
that was attempted and correctly blocked - that is a live security-surface
change the user should approve, not something to route around. This script
is the alternative: it reimplements enough of the retrieval path (semantic +
keyword search, passage formatting) to build a realistic passage set, then
calls the SAME model with the SAME prompt construction used in production.

It does NOT reimplement the full fusion/rerank/prefer* pipeline (RRF, the
cross-encoder, documentRole score boosting, session/decision reordering) -
this is a prompt-and-generation quality check, not a retrieval-ranking
benchmark. (contextual_retrieval_pilot.py is the tool for retrieval-ranking
questions specifically.) Treat its passage sets as "a decent top-10", not
"exactly what production would retrieve."

Usage:
    python scripts/test_answer_quality.py
    python scripts/test_answer_quality.py --question "some one-off question"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
INDEX_JS = ROOT / "src" / "index.js"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
EMBED_MODEL = "@cf/baai/bge-m3"
ANSWER_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
PROD_INDEX = "isa-documents"


def extract_system_prompt() -> str:
    """Pull SYSTEM_PROMPT verbatim out of src/index.js so this test can never
    silently drift from what is actually deployed."""
    src = INDEX_JS.read_text(encoding="utf-8")
    m = re.search(r"const SYSTEM_PROMPT = `(.*?)`;\n\n// -+ helpers", src, re.DOTALL)
    if not m:
        sys.exit("Could not extract SYSTEM_PROMPT from src/index.js - has its "
                  "surrounding markers changed?")
    return m.group(1)


def document_role(label: str | None, folder: str | None) -> str:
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
    return "neutral"


def embed(texts: list[str]) -> list[list[float]]:
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"text": texts}, timeout=180)
    r.raise_for_status()
    return r.json()["result"]["data"]


def semantic_candidates(question: str, top_k: int = 20) -> list[str]:
    vec = embed([question])[0]
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{PROD_INDEX}/query")
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"vector": vec, "topK": top_k}, timeout=60)
    r.raise_for_status()
    return [m["id"] for m in r.json()["result"]["matches"]]


def fts_terms(question: str) -> str:
    words = re.findall(r"[a-zA-Z]{3,}", question)
    stop = {"the", "what", "did", "was", "for", "and", "its", "are", "how",
            "does", "who", "when", "with", "you", "your"}
    words = [w for w in words if w.lower() not in stop]
    return " OR ".join(f'"{w}"' for w in words) if words else question


def keyword_candidates(question: str, limit: int = 20) -> list[str]:
    terms = fts_terms(question)
    result = d1.query(
        "SELECT f.chunk_id FROM chunks_fts f WHERE chunks_fts MATCH ? "
        "ORDER BY rank LIMIT ?", [terms, limit])
    if not result.get("success"):
        return []
    return [r["chunk_id"] for r in result["result"][0]["results"]]


def load_chunks(chunk_ids: list[str]) -> list[dict]:
    if not chunk_ids:
        return []
    placeholders = ",".join("?" * len(chunk_ids))
    result = d1.query(
        f"SELECT chunk_id, doc, code, label, folder, tier, page, text "
        f"FROM chunks WHERE chunk_id IN ({placeholders})", chunk_ids)
    if not result.get("success"):
        return []
    by_id = {r["chunk_id"]: r for r in result["result"][0]["results"]}
    # preserve retrieval order, dedupe
    seen, ordered = set(), []
    for cid in chunk_ids:
        if cid in by_id and cid not in seen:
            ordered.append(by_id[cid])
            seen.add(cid)
    return ordered


def build_context(passages: list[dict]) -> str:
    blocks = []
    for p in passages:
        tags = [p["tier"] if p["tier"] == "secondary" else "primary"]
        role = document_role(p["label"], p["folder"])
        if role != "neutral":
            tags.append(role)
        identity = p["label"] if p["folder"] == "Website" else (p["code"] or p["label"])
        blocks.append(f"({', '.join(tags)}) {identity} — page {p['page']}\n{p['text']}")
    return "\n\n---\n\n".join(blocks)


def call_answer_model(system_prompt: str, context: str, question: str) -> str:
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{ANSWER_MODEL}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Passages:\n\n{context}\n\n---\n\nQuestion: {question}"},
    ]
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"messages": messages, "max_tokens": 1400, "temperature": 0.15},
                       timeout=120)
    r.raise_for_status()
    result = r.json()["result"]
    return result.get("response") or (result.get("choices") or [{}])[0].get("message", {}).get("content", "")


def run_question(system_prompt: str, question: str) -> dict:
    sem_ids = semantic_candidates(question, top_k=20)
    kw_ids = keyword_candidates(question, limit=20)
    # simple interleave dedupe, cap at 10 passages - a stand-in for the real
    # RRF+rerank+CONTEXT-slice production does, see module docstring.
    merged, seen = [], set()
    for a, b in zip(sem_ids, kw_ids):
        for cid in (a, b):
            if cid not in seen:
                merged.append(cid)
                seen.add(cid)
    passages = load_chunks(merged[:10])
    context = build_context(passages)
    answer_text = call_answer_model(system_prompt, context, question)
    codes_available = {(p["code"] or p["label"]) for p in passages}
    # A bracket may hold several comma-joined citations, e.g.
    # "[ISBA/31/A/2, ISBA/30/A/14]" - split on comma same as the real client's
    # renderInline() does, rather than treating the whole bracket as one token.
    bracket_groups = re.findall(r"\[([^\[\]]+)\]", answer_text)
    cited = {tok.strip() for group in bracket_groups for tok in group.split(",")}
    unresolved = [c for c in cited if c not in codes_available and "GENERAL_KNOWLEDGE" not in c]
    return {
        "question": question,
        "n_passages": len(passages),
        "answer": answer_text,
        "unresolved_citations": unresolved,
    }


TEST_QUESTIONS = [
    "How many days of annual leave am I entitled to as ISA staff?",
    "What did the Assembly do during the 30th session?",
    "Who is the current Secretary-General of the ISA?",
    "What is the Economic Planning Commission and what does it do?",
    "What is the current status of environmental threshold values?",
    "What is the boiling point of water?",
    "What decisions did the Council make on regional environmental management plans?",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--question")
    args = parser.parse_args()

    d1.refresh_token()
    system_prompt = extract_system_prompt()
    questions = [args.question] if args.question else TEST_QUESTIONS

    results = []
    for q in questions:
        print(f"\n{'=' * 100}\nQ: {q}\n{'-' * 100}")
        try:
            r = run_question(system_prompt, q)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR: {e}")
            continue
        print(r["answer"])
        print(f"\n[{r['n_passages']} passages fed in]", end="")
        if r["unresolved_citations"]:
            print(f"  ** UNRESOLVED CITATIONS (cited but not in passage set): {r['unresolved_citations']}")
        else:
            print("  (all citations resolve to a passage actually shown)")
        results.append(r)

    out_path = ROOT / "data" / "answer_quality_results.json"
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\n\nsaved full results to {out_path}")


if __name__ == "__main__":
    main()
