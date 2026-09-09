"""
Contextual Retrieval pilot: session 30 (Council + Assembly + LTC + FC).

WHY THIS SCOPE
--------------
Session 30 is exactly the case that exposed the bug this pilot exists to
fix: a question about the ASSEMBLY's work at the 30th session retrieved only
Council material, because chunks are embedded and keyword-indexed in
isolation - nothing in a chunk's own text or vector says which organ or
session it belongs to, so a terse Assembly document with few keywords loses
the ranking race against denser Council material discussing similar
recurring topics (budgets, work programmes).

Anthropic's Contextual Retrieval (https://www.anthropic.com/engineering/
contextual-retrieval) fixes this class of failure by prepending a short
document-identity blurb to each chunk before it is embedded and indexed,
so the chunk's own vector and keyword profile carry the context that used
to live only in metadata columns nothing searched against. Their version
generates that blurb with an LLM reading the whole document; this corpus
already has reliable STRUCTURED metadata for every chunk (code, which
encodes session and organ; tier; the same documentRole() classification the
live reranker already uses) - so the blurb here is built deterministically
from that metadata instead of an LLM call. Cheaper, faster, and exactly as
accurate as the metadata already is.

WHAT THIS SCRIPT DOES
----------------------
1. Pulls every session-30 chunk from D1 (code LIKE 'ISBA/30/%').
2. Builds a contextual prefix per chunk from its own code/label/folder/date.
3. Embeds (prefix + original text) with bge-m3 - the SAME model and
   dimensions as production - and upserts into an ISOLATED pilot Vectorize
   index ("isa-documents-pilot"), created separately so this cannot affect
   the live chatbot no matter what the pilot finds.
4. Also builds a local SQLite FTS5 index of the same contextualized text,
   to compare keyword ranking the same way chunks_fts does in production.
5. Runs a fixed set of known-failure test questions against BOTH:
     (a) BASELINE - the live production index/FTS, results filtered down to
         session 30 after the fact (same corpus scope, uncontextualized).
     (b) PILOT - the new contextual index/FTS (session 30 only, by
         construction).
   and reports, per question, where the actually-correct document lands in
   each ranking.

This never writes to the production `chunks`, `chunks_fts`, or
"isa-documents" Vectorize index - only to the new pilot index and a local
SQLite file. Safe to run repeatedly.

Usage:
    python scripts/contextual_retrieval_pilot.py --build     # embed + upsert
    python scripts/contextual_retrieval_pilot.py --test       # run comparison
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402  (shared client - see scripts/d1.py)

ROOT = Path(__file__).resolve().parent.parent
PILOT_DB = ROOT / "data" / "contextual_pilot.sqlite"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
EMBED_MODEL = "@cf/baai/bge-m3"
DIMENSIONS = 1024
PROD_INDEX = "isa-documents"
PILOT_INDEX = "isa-documents-pilot"
SESSION_CODE_PREFIX = "ISBA/30/%"
SESSION_LABEL = "30th"

ORGAN_NAMES = {
    "A": "Assembly",
    "C": "Council",
    "LTC": "Legal and Technical Commission",
    "FC": "Finance Committee",
    "ST": "Secretariat (internal administrative document)",
}


def organ_from_code(code: str | None) -> str | None:
    if not code:
        return None
    parts = code.split("/")
    # ISBA/30/C/4 -> "C" ; ISBA/30/LTC/4 -> "LTC" ; ISBA/ST/AI/... -> "ST"
    if len(parts) >= 3 and parts[1] in ORGAN_NAMES:
        return parts[1]
    if len(parts) >= 3 and parts[2] in ORGAN_NAMES:
        return parts[2]
    return None


def document_role(label: str | None, folder: str | None) -> str:
    """Python mirror of src/index.js documentRole() - kept in sync by hand
    since this is a one-off pilot script, not shared code with the Worker."""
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


def build_prefix(code: str, label: str, folder: str, tier: str, pubdate: str | None) -> str:
    organ_key = organ_from_code(code)
    organ = ORGAN_NAMES.get(organ_key, "the Authority")
    role = document_role(label, folder)
    role_phrase = {
        "decision": "a decision",
        "narrative": "a narrative or reporting document",
        "neutral": "a document",
    }[role]
    date_phrase = f", dated {pubdate}" if pubdate else ""
    title = (label or "").split("–", 1)[-1].strip() or label or code
    return (
        f"This passage is from {code} (“{title}”), {role_phrase} of "
        f"the {organ} of the International Seabed Authority at its "
        f"{SESSION_LABEL} session{date_phrase}."
    )


def embed(texts: list[str], _retried: bool = False, _attempt: int = 0):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    try:
        response = requests.post(
            url, headers={"Authorization": f"Bearer {d1.token()}"},
            json={"text": texts}, timeout=180)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 3:
            raise
        time.sleep(2 ** _attempt)
        return embed(texts, _retried=_retried, _attempt=_attempt + 1)
    if response.status_code in (401, 403) and not _retried:
        d1.refresh_token()
        return embed(texts, _retried=True)
    if response.status_code != 200:
        raise RuntimeError(f"embed failed HTTP {response.status_code}: {response.text[:200]}")
    data = response.json()["result"]["data"]
    return data


def query_vector(vec: list[float], index: str, top_k: int = 30) -> list[dict]:
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{index}/query")
    response = requests.post(
        url, headers={"Authorization": f"Bearer {d1.token()}"},
        json={"vector": vec, "topK": top_k, "returnMetadata": "all"}, timeout=60)
    if response.status_code != 200:
        raise RuntimeError(f"query failed HTTP {response.status_code}: {response.text[:200]}")
    return response.json()["result"]["matches"]


def upsert_vectors(vectors: list[dict], index: str, _attempt: int = 0) -> None:
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{index}/upsert")
    body = "\n".join(json.dumps(v) for v in vectors)
    try:
        response = requests.post(
            url, headers={"Authorization": f"Bearer {d1.token()}",
                           "Content-Type": "application/x-ndjson"},
            data=body.encode("utf-8"), timeout=180)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 3:
            raise
        time.sleep(2 ** _attempt)
        return upsert_vectors(vectors, index, _attempt=_attempt + 1)
    if response.status_code not in (200, 201, 202):
        raise RuntimeError(f"upsert failed HTTP {response.status_code}: {response.text[:200]}")


def fetch_session_chunks() -> list[dict]:
    result = d1.query(
        "SELECT chunk_id, doc, code, label, folder, tier, pubdate, page, text "
        "FROM chunks WHERE code LIKE ?", [SESSION_CODE_PREFIX])
    rows = result["result"][0]["results"]
    print(f"{len(rows):,} session-30 chunks pulled from D1")
    return rows


def build_pilot_sqlite(rows: list[dict]) -> None:
    """Idempotent: if the pilot DB already has this exact chunk set (same
    row count) from a prior run, leave it and its `embedded` progress alone
    so a re-run after a connection reset resumes instead of restarting."""
    PILOT_DB.parent.mkdir(exist_ok=True)
    if PILOT_DB.exists():
        conn = sqlite3.connect(PILOT_DB)
        try:
            existing = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        except sqlite3.OperationalError:
            existing = 0
        conn.close()
        if existing == len(rows):
            print(f"pilot DB already has all {existing:,} rows - keeping it (resuming embed progress)")
            return
        print(f"pilot DB has {existing:,} rows, expected {len(rows):,} - rebuilding from scratch")
        PILOT_DB.unlink()

    conn = sqlite3.connect(PILOT_DB)
    conn.executescript("""
        CREATE TABLE chunks (
            chunk_id TEXT PRIMARY KEY, code TEXT, label TEXT, folder TEXT,
            tier TEXT, pubdate TEXT, page INTEGER, text TEXT, prefix TEXT,
            embedded INTEGER NOT NULL DEFAULT 0
        );
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            chunk_id UNINDEXED, contextual_text
        );
    """)
    for r in rows:
        prefix = build_prefix(r["code"], r["label"], r["folder"], r["tier"], r["pubdate"])
        conn.execute(
            "INSERT INTO chunks (chunk_id, code, label, folder, tier, pubdate, page, text, prefix) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (r["chunk_id"], r["code"], r["label"], r["folder"], r["tier"],
             r["pubdate"], r["page"], r["text"], prefix))
        conn.execute(
            "INSERT INTO chunks_fts (chunk_id, contextual_text) VALUES (?,?)",
            (r["chunk_id"], f"{prefix} {r['text']}"))
    conn.commit()
    conn.close()
    print(f"wrote {len(rows):,} rows to {PILOT_DB.name} (chunks + chunks_fts)")


def do_build() -> None:
    rows = fetch_session_chunks()
    if not rows:
        print("No session-30 chunks found - nothing to build.")
        return

    build_pilot_sqlite(rows)

    conn = sqlite3.connect(PILOT_DB)
    pending_ids = {r[0] for r in conn.execute(
        "SELECT chunk_id FROM chunks WHERE embedded = 0").fetchall()}
    conn.close()
    rows = [r for r in rows if r["chunk_id"] in pending_ids]
    if not rows:
        print("All chunks already embedded in a prior run - nothing left to do.")
        return
    print(f"{len(rows):,} chunks still need embedding+upsert")

    d1.refresh_token()
    BATCH = 20
    embedded = 0
    conn = sqlite3.connect(PILOT_DB)
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        prefixed = [
            f"{build_prefix(r['code'], r['label'], r['folder'], r['tier'], r['pubdate'])} {r['text']}"
            for r in batch
        ]
        vectors_data = embed(prefixed)
        vectors = [
            {"id": r["chunk_id"], "values": vec,
             "metadata": {"code": r["code"] or "", "label": (r["label"] or "")[:200]}}
            for r, vec in zip(batch, vectors_data)
        ]
        upsert_vectors(vectors, PILOT_INDEX)
        conn.executemany(
            "UPDATE chunks SET embedded = 1 WHERE chunk_id = ?",
            [(r["chunk_id"],) for r in batch])
        conn.commit()
        embedded += len(batch)
        print(f"  embedded+upserted {embedded:,}/{len(rows):,}")
    conn.close()
    print(f"done: {embedded:,} contextual vectors in '{PILOT_INDEX}'")


# --------------------------------------------------------------- test cases

# Each case: the query, and a predicate identifying the "correct" document(s)
# by code prefix - drawn from real failures/feedback surfaced this session.
TEST_CASES = [
    {
        "question": "What did the Assembly do during the 30th session?",
        "want_code_prefix": "ISBA/30/A/",
    },
    {
        "question": "What decisions on financial and budgetary matters did the Assembly make at its 30th session?",
        "want_code_prefix": "ISBA/30/A/",
    },
    {
        "question": "What did the Finance Committee report at the 30th session?",
        "want_code_prefix": "ISBA/30/FC/",
    },
    {
        "question": "What did the Legal and Technical Commission recommend at the 30th session?",
        "want_code_prefix": "ISBA/30/LTC/",
    },
]


def rank_of_first_match(matches: list[dict], want_prefix: str) -> int | None:
    for i, m in enumerate(matches):
        code = (m.get("metadata") or {}).get("code") or ""
        if code.startswith(want_prefix):
            return i + 1
    return None


def baseline_semantic_rank(question: str, want_prefix: str) -> int | None:
    vec = embed([question])[0]
    # Vectorize caps topK at 50 when returnMetadata="all" (see query_vector).
    matches = query_vector(vec, PROD_INDEX, top_k=50)
    session_only = [m for m in matches
                    if ((m.get("metadata") or {}).get("code") or "").startswith("ISBA/30/")]
    return rank_of_first_match(session_only, want_prefix)


def pilot_semantic_rank(question: str, want_prefix: str) -> int | None:
    vec = embed([question])[0]
    matches = query_vector(vec, PILOT_INDEX, top_k=30)
    return rank_of_first_match(matches, want_prefix)


def fts_terms(question: str) -> str:
    words = re.findall(r"[a-zA-Z]{3,}", question)
    stop = {"the", "what", "did", "was", "for", "and", "its", "session", "during"}
    words = [w for w in words if w.lower() not in stop]
    return " OR ".join(f'"{w}"' for w in words) if words else question


def baseline_keyword_rank(question: str, want_prefix: str) -> int | None:
    terms = fts_terms(question)
    result = d1.query(
        """SELECT f.chunk_id, c.code FROM chunks_fts f
           JOIN chunks c ON c.chunk_id = f.chunk_id
           WHERE chunks_fts MATCH ? ORDER BY rank LIMIT 500""",
        [terms])
    rows = result["result"][0]["results"] if result.get("success") else []
    session_only = [r for r in rows if (r.get("code") or "").startswith("ISBA/30/")]
    for i, r in enumerate(session_only):
        if (r.get("code") or "").startswith(want_prefix):
            return i + 1
    return None


def pilot_keyword_rank(question: str, want_prefix: str) -> int | None:
    terms = fts_terms(question)
    conn = sqlite3.connect(PILOT_DB)
    try:
        rows = conn.execute(
            """SELECT c.code FROM chunks_fts f
               JOIN chunks c ON c.chunk_id = f.chunk_id
               WHERE chunks_fts MATCH ? ORDER BY rank LIMIT 30""",
            (terms,)).fetchall()
    except sqlite3.OperationalError as e:
        print(f"    (pilot FTS query error: {e})")
        return None
    finally:
        conn.close()
    for i, (code,) in enumerate(rows):
        if (code or "").startswith(want_prefix):
            return i + 1
    return None


def do_test() -> None:
    if not PILOT_DB.exists():
        sys.exit("Run --build first.")

    d1.refresh_token()
    print(f"{'question':<70} {'baseline sem':>12} {'pilot sem':>10} {'baseline kw':>12} {'pilot kw':>9}")
    print("-" * 118)
    for case in TEST_CASES:
        q, want = case["question"], case["want_code_prefix"]
        bs = baseline_semantic_rank(q, want)
        ps = pilot_semantic_rank(q, want)
        bk = baseline_keyword_rank(q, want)
        pk = pilot_keyword_rank(q, want)
        fmt = lambda v: "not in top" if v is None else str(v)
        print(f"{q[:68]:<70} {fmt(bs):>12} {fmt(ps):>10} {fmt(bk):>12} {fmt(pk):>9}")
        time.sleep(0.3)  # be polite to the embedding API between test cases


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    if args.build:
        do_build()
    elif args.test:
        do_test()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
