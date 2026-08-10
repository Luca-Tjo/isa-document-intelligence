"""
Split extracted page text into passages for search.

WHY CHUNKS RATHER THAN WHOLE DOCUMENTS
--------------------------------------
A 200-page report is one document but hundreds of separate topics. Embedding it
whole produces a single blurred average that matches nothing well. Splitting it
into passages lets the chatbot find the paragraph that actually answers the
question — and cite the page it came from.

Passages overlap slightly so a sentence spanning a boundary is not lost from
both sides.

Chunks are built per unique blob, not per inventory row: duplicate files share
content, so embedding them once is both cheaper and stops the chatbot citing
the same passage several times.

Usage:
    python scripts/build_chunks.py            # build all
    python scripts/build_chunks.py --stats    # report only
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"

# bge-m3 accepts far longer inputs, but shorter passages retrieve more precisely.
# Roughly 350 words is about 500 tokens in English and rather more in Chinese,
# comfortably inside the model's window either way.
WORDS_PER_CHUNK = 350
OVERLAP_WORDS = 35
MIN_CHUNK_WORDS = 20        # ignore fragments too small to mean anything

# A hard character cap alongside the word count. Counting words alone is unsafe:
# scripts without spaces (Chinese, Japanese) and broken-font artefacts produce
# a handful of "words" spanning hundreds of thousands of characters, which blows
# past the model's 60,000-token context.
MAX_CHUNK_CHARS = 3000

# pdfplumber emits (cid:N) when a PDF's font encoding cannot be mapped to
# Unicode. Such pages contain no readable text — one chunk reached 1.7 million
# characters of pure (cid:0). Embedding it would cost money and return noise.
CID_ARTEFACT = re.compile(r"\(cid:\d+\)")


def clean(text: str) -> str:
    """Tidy extraction artefacts that would otherwise waste tokens."""
    text = CID_ARTEFACT.sub("", text or "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Page furniture that carries no meaning.
    text = re.sub(r"^\s*(Page\s+)?\d+\s*$", "", text, flags=re.MULTILINE)
    return text.strip()


def is_garbage(text: str) -> bool:
    """True when a page is mostly unmappable font artefacts."""
    if not text:
        return True
    artefacts = len(CID_ARTEFACT.findall(text))
    return artefacts > 20 and artefacts * 8 > len(text) * 0.5


def chunk_pages(pages: list[tuple[int, str]]) -> list[tuple[int, int, str]]:
    """
    Turn (page_no, text) into (page_no, chunk_index, chunk_text).

    Chunks are built across the whole document so a passage may span a page
    break; it is attributed to the page where it STARTS, which is what a
    citation should point a reader to.
    """
    words: list[tuple[str, int]] = []
    for page_no, text in pages:
        cleaned = clean(text)
        if is_garbage(cleaned):
            continue
        for word in cleaned.split():
            # A single "word" longer than the cap is a run of unspaced script or
            # an extraction artefact; split it rather than let it dominate.
            if len(word) > MAX_CHUNK_CHARS:
                for start in range(0, len(word), MAX_CHUNK_CHARS):
                    words.append((word[start:start + MAX_CHUNK_CHARS], page_no))
            else:
                words.append((word, page_no))

    if len(words) < MIN_CHUNK_WORDS:
        return []

    chunks = []
    index = 0
    position = 0
    step = WORDS_PER_CHUNK - OVERLAP_WORDS

    while position < len(words):
        window = words[position:position + WORDS_PER_CHUNK]
        if len(window) < MIN_CHUNK_WORDS and index > 0:
            break

        # Honour the character cap even when the word count is well under
        # target, then advance only past what was actually consumed.
        consumed = 0
        length = 0
        for word, _ in window:
            extra = len(word) + 1
            if length + extra > MAX_CHUNK_CHARS and consumed > 0:
                break
            length += extra
            consumed += 1

        used = window[:consumed]
        text = " ".join(word for word, _ in used)
        if len(text.split()) >= MIN_CHUNK_WORDS or index == 0:
            chunks.append((used[0][1], index, text))
            index += 1

        advance = max(consumed - OVERLAP_WORDS, 1) if consumed < len(window) else step
        position += advance

    return chunks


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id    TEXT PRIMARY KEY,      -- {sha256}:{index}
            sha256      TEXT NOT NULL,
            page_no     INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            text        TEXT NOT NULL,
            words       INTEGER NOT NULL,
            embedded    INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_sha ON chunks(sha256);
        CREATE INDEX IF NOT EXISTS idx_chunks_embedded ON chunks(embedded);
    """)
    connection.commit()


def stats(connection: sqlite3.Connection) -> None:
    total, words = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(words),0) FROM chunks").fetchone()
    documents = connection.execute(
        "SELECT COUNT(DISTINCT sha256) FROM chunks").fetchone()[0]
    embedded = connection.execute(
        "SELECT COUNT(*) FROM chunks WHERE embedded = 1").fetchone()[0]

    print(f"Chunks            {total:,}")
    print(f"  from documents  {documents:,}")
    print(f"  total words     {words:,}")
    print(f"  already embedded {embedded:,}")

    if total:
        # bge-m3 is charged per input token. Roughly 1.35 tokens per word across
        # a multilingual corpus; non-Latin scripts tokenise less efficiently.
        tokens = words * 1.35
        print(f"\nEstimated embedding cost at $0.012 per million tokens:")
        print(f"  ~{tokens/1e6:.1f}M tokens  ->  ${tokens/1e6*0.012:.2f}")
        print(f"\nVectorize storage: {total:,} vectors x 1024 dimensions")
        print(f"  = {total*1024/1e6:.0f}M dimensions  ->  "
              f"${total*1024/1e8*0.05:.2f}/month")


def main() -> None:
    parser = argparse.ArgumentParser(description="Split page text into passages")
    parser.add_argument("--stats", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)
    init_db(connection)

    if args.stats:
        stats(connection)
        connection.close()
        return

    pending = [r[0] for r in connection.execute("""
        SELECT DISTINCT e.sha256 FROM extracted e
        LEFT JOIN chunks c ON c.sha256 = e.sha256
        WHERE e.error IS NULL AND e.word_count > 0 AND c.sha256 IS NULL
    """)]

    if not pending:
        print("Nothing to chunk.")
        stats(connection)
        connection.close()
        return

    print(f"Chunking {len(pending):,} documents "
          f"({WORDS_PER_CHUNK} words per passage, {OVERLAP_WORDS} overlap)\n")

    written = skipped = 0
    batch = []

    for digest in tqdm(pending, unit="doc", ncols=84):
        pages = connection.execute(
            "SELECT page_no, text FROM pages WHERE sha256 = ? ORDER BY page_no",
            (digest,)).fetchall()

        produced = chunk_pages(pages)
        if not produced:
            skipped += 1
            continue

        for page_no, index, text in produced:
            # Vectorize caps vector ids at 64 bytes; a full sha256 plus an index
            # is 67. A 20-character prefix is unique across 19,267 documents,
            # and the full digest travels in the vector's metadata anyway.
            batch.append((f"{digest[:20]}:{index}", digest, page_no, index,
                          text, len(text.split())))
        written += len(produced)

        if len(batch) >= 2000:
            connection.executemany(
                "INSERT OR REPLACE INTO chunks "
                "(chunk_id, sha256, page_no, chunk_index, text, words) "
                "VALUES (?,?,?,?,?,?)", batch)
            connection.commit()
            batch.clear()

    if batch:
        connection.executemany(
            "INSERT OR REPLACE INTO chunks "
            "(chunk_id, sha256, page_no, chunk_index, text, words) "
            "VALUES (?,?,?,?,?,?)", batch)
        connection.commit()

    print(f"\nWrote {written:,} chunks  |  {skipped:,} documents had too little text\n")
    stats(connection)
    connection.close()


if __name__ == "__main__":
    main()
