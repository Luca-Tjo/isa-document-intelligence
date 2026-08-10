"""
Prove the vector index works: embed a question, retrieve passages, show them.

Checking that vectors uploaded is not enough — the meaningful test is whether a
question finds text that answers it. This embeds a query, searches Vectorize,
then pulls the matching passage text from the local store to display.

Usage: python scripts/verify_vectorize.py ["your question"]
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import requests

from embed_chunks import ACCOUNT_ID, INDEX, MODEL, refresh_token, token

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

QUESTIONS = sys.argv[1:] or [
    "environmental management plan for the Clarion-Clipperton Zone",
    "financial terms of exploitation contracts",
]


def index_info() -> dict:
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{INDEX}/info")
    response = requests.get(url, headers={"Authorization": f"Bearer {token()}"}, timeout=60)
    return response.json().get("result", {})


def search(question: str, top_k: int = 4) -> list[dict]:
    embed_url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}"
    response = requests.post(
        embed_url, headers={"Authorization": f"Bearer {token()}"},
        json={"text": [question]}, timeout=120)
    vector = response.json()["result"]["data"][0]

    query_url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
                 f"/vectorize/v2/indexes/{INDEX}/query")
    response = requests.post(
        query_url, headers={"Authorization": f"Bearer {token()}"},
        json={"vector": vector, "topK": top_k, "returnMetadata": "all"}, timeout=120)
    payload = response.json()
    if not payload.get("success", True):
        print("query failed:", payload.get("errors"))
        return []
    return payload.get("result", {}).get("matches", [])


def main() -> None:
    refresh_token()

    info = index_info()
    print("VECTORIZE INDEX")
    print(f"  vectors stored : {info.get('vectorCount', 'unknown'):,}"
          if isinstance(info.get("vectorCount"), int) else
          f"  vectors stored : {info.get('vectorCount')}")
    print(f"  dimensions     : {info.get('dimensions')}")
    print(f"  note           : the count can lag a few minutes behind uploads\n")

    connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    for question in QUESTIONS:
        print("=" * 74)
        print(f"QUESTION: {question}")
        print("=" * 74)
        matches = search(question)
        if not matches:
            print("  no matches — the index may still be building\n")
            continue

        for match in matches:
            row = connection.execute("""
                SELECT c.text, c.page_no, cl.display_label, cl.folder
                FROM chunks c
                LEFT JOIN downloads d  ON d.sha256 = c.sha256
                LEFT JOIN classified cl ON cl.row_key = d.row_key
                WHERE c.chunk_id = ? LIMIT 1
            """, (match["id"],)).fetchone()

            score = match.get("score", 0)
            if not row:
                print(f"  [{score:.3f}] {match['id']}  (text not found locally)")
                continue

            text, page_no, label, folder = row
            print(f"\n  [score {score:.3f}]  page {page_no}")
            print(f"  {label[:88] if label else '(unlabelled)'}")
            print(f"  {folder}")
            snippet = " ".join(text.split())[:260]
            print(f"  \"{snippet}...\"")
        print()

    connection.close()


if __name__ == "__main__":
    main()
