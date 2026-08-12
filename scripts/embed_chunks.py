"""
Embed passages with bge-m3 and store them in Cloudflare Vectorize.

WHAT AN EMBEDDING IS
--------------------
A list of 1,024 numbers describing what a passage MEANS. Passages about similar
things end up with similar numbers, so a question can find relevant text even
when it shares no words with it — and, because bge-m3 is multilingual, an
English question can retrieve a French passage.

Vectors go straight to Vectorize rather than being stored locally: 180,000
vectors would be roughly 740 MB on disk for no benefit.

The passage TEXT stays in D1, uploaded separately, because Vectorize returns
identifiers and scores rather than content.

Usage:
    python scripts/embed_chunks.py --limit 500   # pilot, measures real cost
    python scripts/embed_chunks.py               # everything outstanding
    python scripts/embed_chunks.py --status
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
MODEL = "@cf/baai/bge-m3"
INDEX = "isa-documents"
DIMENSIONS = 1024              # measured, not assumed — see wrangler.toml

# bge-m3 accepts 60,000 tokens per request. A fixed passage count cannot respect
# that: English runs roughly one token per four characters, but Chinese and
# Arabic approach one token per character, so 25 passages of 3,000 characters is
# 19,000 tokens of English and 75,000 of Chinese.
#
# Batches are therefore built to a CHARACTER budget. The first version of this
# assumed the worst case was one token per character and set the budget to
# 40,000. That was still too generous, and it left 50 passages unembedded:
# measured on real Chinese text, 36,258 characters produced 60,575 tokens —
# 1.67 tokens per character, not 1.0.
#
# 30,000 characters is roughly 50,000 tokens at that density, which leaves
# headroom for a script denser still. But the budget is only a first guess: the
# GUARANTEE is that an oversized batch is split in half and retried — see
# work(). Do not tune this number in place of that; guessing a budget is what
# produced this bug twice.
EMBED_BATCH = 25            # upper bound on passages per call
CHAR_BUDGET = 30_000        # and never more than this many characters
UPSERT_BATCH = 500             # vectors per Vectorize upsert
WORKERS = 4

PRICE_PER_TOKEN = 0.012 / 1_000_000
WORDS_TO_TOKENS = 1.35         # multilingual corpora tokenise less efficiently

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

_token_lock = threading.Lock()
_token: str | None = None


def refresh_token() -> str:
    """Wrangler's OAuth token is short-lived; running wrangler renews it."""
    global _token
    with _token_lock:
        try:
            subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
                           capture_output=True, timeout=120, check=False)
        except Exception:  # noqa: BLE001
            pass
        for path in CONFIG_PATHS:
            try:
                match = re.search(r'oauth_token\s*=\s*"([^"]+)"',
                                  path.read_text(encoding="utf-8"))
                if match:
                    _token = match.group(1)
                    return _token
            except OSError:
                continue
        sys.exit("No wrangler token. Run: npx.cmd wrangler login")


def token() -> str:
    return _token if _token else refresh_token()


def embed(texts: list[str], _retried: bool = False) -> tuple[list[list[float]] | None, str | None]:
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}"
    try:
        response = requests.post(
            url, headers={"Authorization": f"Bearer {token()}"},
            json={"text": texts}, timeout=180)
    except Exception as error:  # noqa: BLE001
        return None, f"request failed: {str(error)[:120]}"

    if response.status_code in (401, 403) and not _retried:
        refresh_token()
        return embed(texts, _retried=True)

    if response.status_code != 200:
        return None, f"HTTP {response.status_code}: {response.text[:140]}"

    payload = response.json()
    data = (payload.get("result") or {}).get("data")
    if not data or len(data) != len(texts):
        return None, f"unexpected response shape: {str(payload)[:140]}"

    for vector in data:
        if len(vector) != DIMENSIONS:
            return None, f"expected {DIMENSIONS} dimensions, got {len(vector)}"
    return data, None


def oversized(error: str) -> bool:
    """
    True when a batch was rejected for being too long, rather than for any other
    reason. Splitting helps only in that case — halving a batch that failed
    authentication would just fail twice.

    The message reads:
        HTTP 400: AiError: Max context reached 60575 tokens but model
        supports only 60000
    """
    lowered = error.lower()
    return any(phrase in lowered for phrase in
               ("max context", "context length", "context window", "too long"))


def upsert(vectors: list[dict], _retried: bool = False) -> str | None:
    """Send vectors to Vectorize as NDJSON."""
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{INDEX}/upsert")
    body = "\n".join(json.dumps(v) for v in vectors)
    try:
        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {token()}",
                     "Content-Type": "application/x-ndjson"},
            data=body.encode("utf-8"), timeout=180)
    except Exception as error:  # noqa: BLE001
        return f"request failed: {str(error)[:120]}"

    if response.status_code in (401, 403) and not _retried:
        refresh_token()
        return upsert(vectors, _retried=True)

    if response.status_code not in (200, 201, 202):
        return f"HTTP {response.status_code}: {response.text[:160]}"
    return None


def status(connection: sqlite3.Connection) -> None:
    total, done, words = connection.execute("""
        SELECT COUNT(*), COALESCE(SUM(embedded),0), COALESCE(SUM(words),0) FROM chunks
    """).fetchone()
    remaining_words = connection.execute(
        "SELECT COALESCE(SUM(words),0) FROM chunks WHERE embedded = 0").fetchone()[0]

    print(f"Passages embedded   {done:,} / {total:,}  ({100*done/max(total,1):.1f}%)")
    if remaining_words:
        tokens = remaining_words * WORDS_TO_TOKENS
        print(f"Remaining           ~{tokens/1e6:.1f}M tokens  "
              f"-> ${tokens*PRICE_PER_TOKEN:.2f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Embed passages into Vectorize")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)

    if args.status:
        status(connection)
        connection.close()
        return

    rows = connection.execute("""
        SELECT chunk_id, sha256, page_no, chunk_index, text, words
        FROM chunks WHERE embedded = 0 ORDER BY sha256, chunk_index
    """).fetchall()
    if args.limit:
        rows = rows[:args.limit]

    if not rows:
        print("Nothing to embed.")
        status(connection)
        connection.close()
        return

    words = sum(r[5] for r in rows)
    estimate = words * WORDS_TO_TOKENS * PRICE_PER_TOKEN
    print(f"Embedding {len(rows):,} passages with {MODEL}")
    print(f"Estimated cost ${estimate:.2f}\n")

    refresh_token()

    # Build batches that respect both the passage count and the character budget.
    batches: list[list] = []
    current: list = []
    current_chars = 0
    for row in rows:
        size = len(row[4])
        if current and (len(current) >= EMBED_BATCH or current_chars + size > CHAR_BUDGET):
            batches.append(current)
            current, current_chars = [], 0
        current.append(row)
        current_chars += size
    if current:
        batches.append(current)
    embedded = failed = 0
    pending_vectors: list[dict] = []
    pending_ids: list[str] = []
    seen_errors: set[str] = set()
    write_lock = threading.Lock()
    progress = tqdm(total=len(rows), unit="chunk", ncols=84)

    def flush() -> None:
        """Send accumulated vectors and mark them done."""
        nonlocal pending_vectors, pending_ids, embedded, failed
        if not pending_vectors:
            return
        error = upsert(pending_vectors)
        if error:
            tqdm.write(f"  upsert failed: {error}")
            failed += len(pending_vectors)
        else:
            connection.executemany(
                "UPDATE chunks SET embedded = 1 WHERE chunk_id = ?",
                [(cid,) for cid in pending_ids])
            connection.commit()
            embedded += len(pending_vectors)
        pending_vectors = []
        pending_ids = []

    def work(batch):
        """
        Embed a batch, halving it and retrying if the model says it is too long.

        Returns a LIST of (rows, vectors, error) so that a batch which had to be
        split still reports a result for each half.

        The split is done by recursion rather than by pushing halves back onto
        the list of pending batches. upload_chunks_to_d1.py learned that the hard
        way: inserting into the list it was iterating over made index() match the
        wrong element and reprocess batches endlessly — 41,621 spurious failures.
        Recursion cannot do that, and it terminates because the batch halves each
        time and a single passage is never split again.
        """
        texts = [r[4] for r in batch]
        vectors, error = embed(texts)

        if error and len(batch) > 1 and oversized(error):
            half = len(batch) // 2
            return work(batch[:half]) + work(batch[half:])

        return [(batch, vectors, error)]

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, b) for b in batches]
        for future in as_completed(futures):
            # One submitted batch can come back as several results if it had to
            # be split, so every result is handled rather than just the first.
            for batch, vectors, error in future.result():
                if error:
                    # Every distinct message is reported once, however often it
                    # occurs. Capping this by failure COUNT is what left an
                    # earlier upload failing 21,827 times in silence.
                    if error not in seen_errors:
                        seen_errors.add(error)
                        tqdm.write(f"  embed failed: {error}")
                    failed += len(batch)
                    progress.update(len(batch))
                    continue

                with write_lock:
                    for row, vector in zip(batch, vectors):
                        chunk_id, sha256, page_no, chunk_index, _, _ = row
                        pending_vectors.append({
                            "id": chunk_id,
                            "values": vector,
                            # Kept small deliberately: Vectorize caps metadata,
                            # and the passage text lives in D1 where it can be
                            # searched by keyword as well.
                            "metadata": {"doc": sha256, "page": page_no},
                        })
                        pending_ids.append(chunk_id)
                    if len(pending_vectors) >= UPSERT_BATCH:
                        flush()
                progress.update(len(batch))
                progress.set_postfix(ok=embedded, fail=failed, refresh=False)

    with write_lock:
        flush()
    progress.close()

    elapsed = time.monotonic() - started
    print(f"\nEmbedded {embedded:,}  |  failed {failed:,}  |  {elapsed/60:.1f} min")
    if embedded:
        actual = sum(r[5] for r in rows[:embedded]) * WORDS_TO_TOKENS * PRICE_PER_TOKEN
        print(f"Approximate spend  ${actual:.2f}")
    status(connection)
    connection.close()


if __name__ == "__main__":
    main()
