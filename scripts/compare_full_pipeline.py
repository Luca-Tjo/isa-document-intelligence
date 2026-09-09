"""
Full-pipeline comparison: baseline production index vs. the new full-corpus
contextual index, on real generated answers - not just retrieval rank.

Reimplements the real production path as faithfully as a read-only script
can: semantic top-50 + keyword top-50 -> RRF fuse (same RRF_K=60 formula) ->
top-70 pool -> cross-encoder rerank with the same documentRole() boost
(decision x1.4, narrative x0.85) -> top-8 -> build_context() exactly as
answer() does -> call the real ANSWER_MODEL with the real SYSTEM_PROMPT
(extracted live from src/index.js).

The only thing NOT reimplemented: exactCodeSearch / sessionAnchorSearch /
flagshipAnchorSearch / the preferX() reordering passes after rerank. Those
are additional signal sources fused ALONGSIDE semantic+keyword in
production, so this is a slightly weaker baseline than the real thing on
both sides equally - a fair A/B, not an inflated case for either index.

Usage:
    python scripts/compare_full_pipeline.py
"""

from __future__ import annotations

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
RERANK_MODEL = "@cf/baai/bge-reranker-base"
ANSWER_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
BASELINE_INDEX = "isa-documents"
CONTEXTUAL_INDEX = "isa-documents-contextual"
RRF_K = 60
RERANK_CHARS = 1200
POOL = 70
CONTEXT = 8


def extract_system_prompt() -> str:
    src = INDEX_JS.read_text(encoding="utf-8")
    m = re.search(r"const SYSTEM_PROMPT = `(.*?)`;\n\n// -+ helpers", src, re.DOTALL)
    if not m:
        sys.exit("Could not extract SYSTEM_PROMPT from src/index.js")
    return m.group(1)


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


def role_boost(role):
    return {"decision": 1.4, "narrative": 0.85, "procedural": 0.5}.get(role, 1)


def embed(texts):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"text": texts}, timeout=60)
    r.raise_for_status()
    return r.json()["result"]["data"]


def semantic_ids(vec, index, top_k=50):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/vectorize/v2/indexes/{index}/query"
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"vector": vec, "topK": top_k}, timeout=60)
    r.raise_for_status()
    return [m["id"] for m in r.json()["result"]["matches"]]


def fts_terms(question):
    words = re.findall(r"[a-zA-Z]{3,}", question)
    stop = {"the", "what", "did", "was", "for", "and", "its", "are", "how",
            "does", "who", "when", "with", "you", "your", "current"}
    words = [w for w in words if w.lower() not in stop]
    return " OR ".join(f'"{w}"' for w in words) if words else question


def keyword_ids(question, limit=50):
    terms = fts_terms(question)
    result = d1.query(
        "SELECT f.chunk_id FROM chunks_fts f WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
        [terms, limit])
    return [r["chunk_id"] for r in result["result"][0]["results"]] if result.get("success") else []


def fuse(*lists):
    scores = {}
    for lst in lists:
        for idx, cid in enumerate(lst):
            scores[cid] = scores.get(cid, 0) + 1 / (RRF_K + idx + 1)
    return [cid for cid, _ in sorted(scores.items(), key=lambda x: -x[1])]


def load_chunks(ids):
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    result = d1.query(
        f"SELECT chunk_id, doc, code, label, folder, tier, page, text "
        f"FROM chunks WHERE chunk_id IN ({ph})", ids)
    return {r["chunk_id"]: r for r in result["result"][0]["results"]} if result.get("success") else {}


def rerank(question, chunk_rows):
    if len(chunk_rows) <= 1:
        return [(1.0, r) for r in chunk_rows]
    contexts = [{"text": (r["text"] or "")[:RERANK_CHARS]} for r in chunk_rows]
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{RERANK_MODEL}"
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"query": question, "contexts": contexts}, timeout=120)
    r.raise_for_status()
    scored = r.json()["result"]["response"]
    boosted = []
    for s in scored:
        row = chunk_rows[s["id"]]
        role = document_role(row["label"], row["folder"])
        boosted.append((s["score"] * role_boost(role), row))
    boosted.sort(key=lambda x: -x[0])
    return boosted


def build_context(passages):
    blocks = []
    for p in passages:
        tags = [p["tier"] if p["tier"] == "secondary" else "primary"]
        role = document_role(p["label"], p["folder"])
        if role != "neutral":
            tags.append(role)
        identity = p["label"] if p["folder"] == "Website" else (p["code"] or p["label"])
        blocks.append(f"({', '.join(tags)}) {identity} — page {p['page']}\n{p['text']}")
    return "\n\n---\n\n".join(blocks)


def call_answer_model(system_prompt, context, question):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{ANSWER_MODEL}"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Passages:\n\n{context}\n\n---\n\nQuestion: {question}"},
    ]
    r = requests.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"messages": messages, "max_tokens": 1200, "temperature": 0.15},
                       timeout=120)
    r.raise_for_status()
    result = r.json()["result"]
    return result.get("response") or (result.get("choices") or [{}])[0].get("message", {}).get("content", "")


def run_pipeline(system_prompt, question, index_name):
    vec = embed([question])[0]
    sem_ids = semantic_ids(vec, index_name, top_k=50)
    kw_ids = keyword_ids(question, limit=50)
    pool_ids = fuse(sem_ids, kw_ids)[:POOL]
    chunk_map = load_chunks(pool_ids)
    chunk_rows = [chunk_map[cid] for cid in pool_ids if cid in chunk_map]
    ranked = rerank(question, chunk_rows)
    top = [row for _, row in ranked[:CONTEXT]]
    context = build_context(top)
    answer_text = call_answer_model(system_prompt, context, question)
    codes_used = [r["code"] or r["label"] for r in top]
    return answer_text, codes_used


TEST_QUESTIONS = [
    "How many days of annual leave am I entitled to as ISA staff?",
    "What did the Assembly do during the 30th session?",
    "Who is the current Secretary-General of the ISA?",
    "What is the Economic Planning Commission and what does it do?",
    "What is the current status of environmental threshold values?",
    "What is the boiling point of water?",
    "What decisions did the Council make on regional environmental management plans?",
    "What did the Finance Committee report at the 30th session?",
    "What did the Legal and Technical Commission recommend at the 30th session?",
    "What is the ECP and tell me its history and current status",
    "What sick leave am I entitled to?",
    "What is the home leave policy?",
    "What is the Enterprise and what is its current status?",
    "What countries are considered LLDCs?",
    "What is a REMP and why does ISA develop them?",
    "What is the Clarion-Clipperton Zone?",
    "What are the main organs of the International Seabed Authority?",
    "What is the current status of the exploitation regulations?",
    "What workshops has ISA held on the Northwest Pacific REMP?",
    "Who has been to the moon?",
]


def main() -> None:
    d1.refresh_token()
    system_prompt = extract_system_prompt()
    results = []

    for i, q in enumerate(TEST_QUESTIONS, 1):
        print(f"\n[{i}/{len(TEST_QUESTIONS)}] {q}")
        row = {"question": q}
        for label, index_name in [("baseline", BASELINE_INDEX), ("contextual", CONTEXTUAL_INDEX)]:
            try:
                answer_text, codes = run_pipeline(system_prompt, q, index_name)
            except Exception as e:  # noqa: BLE001
                answer_text, codes = f"ERROR: {e}", []
            row[label] = {"answer": answer_text, "codes_used": codes}
            print(f"  {label}: {len(answer_text)} chars, top codes {codes[:3]}")
        results.append(row)

    out_path = ROOT / "data" / "pipeline_comparison_results.json"
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nsaved to {out_path}")


if __name__ == "__main__":
    main()
