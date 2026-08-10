"""
OCR the scanned pages — the documents the pipeline currently cannot see at all.

WHY THIS IS NOT OPTIONAL
------------------------
4,770 pages across 774 documents yield no extractable text, and 496 documents
have none whatsoever. For those, every downstream step fails silently: no
language, no document code, wrong folder, nothing in the search index.

The English version of Session 1's ISBA/A/L.1/Rev.1 sat in the corpus as six
blank pages, so Session 1 appeared to contain no English documents at all. It
does. It was simply invisible.

Uses Cloudflare Workers AI vision — same account, no separate API key.

Usage:
    python scripts/ocr_scanned.py --limit 20     # trial
    python scripts/ocr_scanned.py                # everything
    python scripts/ocr_scanned.py --status
"""

from __future__ import annotations

import argparse
import base64
import io
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pypdfium2 as pdfium
import requests
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
# Requires Cloudflare's model licence, accepted once via
# scripts/accept_llama_licence.py. llava-1.5 was tried first and rejected: it
# captions images rather than transcribing them, returning plausible prose that
# is not the page text.
MODEL = "@cf/meta/llama-3.2-11b-vision-instruct"
# Vision inference takes ~40s per page, so throughput is bound by concurrency
# rather than by anything local. At 4 workers the full corpus needed 13 hours.
# This traffic goes to our own Cloudflare account and costs the ISA server
# nothing, so there is no reason to be sparing.
WORKERS = 14
RENDER_SCALE = 2.0          # ~150 dpi; enough for scanned text, small enough to send
MAX_SIDE = 1600

PROMPT = ("Transcribe all text visible in this scanned page of an International "
          "Seabed Authority document. Output only the text, preserving line "
          "breaks and reading order. Do not summarise, describe or comment.")

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

_lock = threading.Lock()
_token: str | None = None


def refresh_token() -> str:
    global _token
    with _lock:
        try:
            subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
                           capture_output=True, timeout=120, check=False)
        except Exception:  # noqa: BLE001
            pass
        for path in CONFIG_PATHS:
            try:
                m = re.search(r'oauth_token\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"))
                if m:
                    _token = m.group(1)
                    return _token
            except OSError:
                continue
        sys.exit("No wrangler token. Run: npx.cmd wrangler login")


def token() -> str:
    return _token or refresh_token()


_render_lock = threading.Lock()


def render_page(pdf_path: Path, page_no: int) -> bytes | None:
    """
    Render one PDF page to JPEG bytes.

    pypdfium2 wraps a C library that is NOT thread-safe. At 4 workers this
    happened to survive; at 14 it failed on 4,739 of 4,767 pages with "render
    failed". Rendering is serialised behind a lock — it takes ~0.1s against a
    ~40s inference call, so throughput is unaffected.
    """
    with _render_lock:
        return _render(pdf_path, page_no)


def _render(pdf_path: Path, page_no: int) -> bytes | None:
    try:
        pdf = pdfium.PdfDocument(str(pdf_path))
        page = pdf[page_no - 1]
        image = page.render(scale=RENDER_SCALE).to_pil()
        if max(image.size) > MAX_SIDE:
            ratio = MAX_SIDE / max(image.size)
            image = image.resize((int(image.width * ratio), int(image.height * ratio)))
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=80)
        pdf.close()
        return buffer.getvalue()
    except Exception:  # noqa: BLE001
        return None


def ocr(image_bytes: bytes, _retried: bool = False) -> tuple[str | None, str | None]:
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{MODEL}"
    try:
        response = requests.post(
            url,
            headers={"Authorization": f"Bearer {token()}"},
            json={"image": list(image_bytes), "prompt": PROMPT, "max_tokens": 2048},
            timeout=240,
        )
    except Exception as error:  # noqa: BLE001
        return None, f"request failed: {str(error)[:110]}"

    if response.status_code in (401, 403) and not _retried:
        refresh_token()
        return ocr(image_bytes, _retried=True)
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}: {response.text[:110]}"

    payload = response.json()
    result = payload.get("result") or {}
    # Image-to-Text models return "description"; text models return "response"
    # or OpenAI-style choices. Accept whichever is present.
    text = result.get("description") or result.get("response") or ""
    if not text and result.get("choices"):
        text = (result["choices"][0].get("message", {}) or {}).get("content") or ""
    return (text.strip() or None), (None if text.strip() else "empty reply")


def targets(connection: sqlite3.Connection, limit: int | None):
    rows = connection.execute("""
        SELECT p.sha256, p.page_no, b.local_path
        FROM pages p
        JOIN blobs b ON b.sha256 = p.sha256
        WHERE p.scanned = 1 AND (p.text IS NULL OR length(p.text) < 40)
          AND b.ext = 'pdf'
        ORDER BY p.sha256, p.page_no
    """).fetchall()
    return rows[:limit] if limit else rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int)
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)

    if args.status:
        total = connection.execute("SELECT COUNT(*) FROM pages WHERE scanned=1").fetchone()[0]
        done = connection.execute(
            "SELECT COUNT(*) FROM pages WHERE scanned=1 AND length(text) >= 40").fetchone()[0]
        print(f"Scanned pages OCR'd: {done:,} / {total:,} ({100*done/max(total,1):.1f}%)")
        connection.close()
        return

    pending = targets(connection, args.limit)
    if not pending:
        print("Nothing to OCR.")
        connection.close()
        return

    print(f"OCR of {len(pending):,} scanned pages with {MODEL}")
    print("These documents are currently invisible to search and misfiled.\n")
    refresh_token()

    done = failed = 0
    progress = tqdm(total=len(pending), unit="page", ncols=84)

    def work(row):
        digest, page_no, local_path = row
        image = render_page(ROOT / local_path, page_no)
        if image is None:
            return digest, page_no, None, "render failed"
        text, error = ocr(image)
        return digest, page_no, text, error

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, row) for row in pending]
        for future in as_completed(futures):
            digest, page_no, text, error = future.result()
            if text:
                connection.execute(
                    "UPDATE pages SET text = ?, words = ? WHERE sha256 = ? AND page_no = ?",
                    (text, len(text.split()), digest, page_no))
                done += 1
            else:
                failed += 1
                if failed <= 3:
                    tqdm.write(f"  failed {digest[:10]} p{page_no}: {error}")
            if (done + failed) % 25 == 0:
                connection.commit()
            progress.update(1)
            progress.set_postfix(ok=done, fail=failed, refresh=False)

    connection.commit()
    progress.close()
    print(f"\nOCR'd {done:,} pages  |  failed {failed:,}")

    # Refresh each affected document's word count so later steps see the text.
    connection.execute("""
        UPDATE extracted SET word_count = (
            SELECT COALESCE(SUM(words), 0) FROM pages WHERE pages.sha256 = extracted.sha256)
        WHERE sha256 IN (SELECT DISTINCT sha256 FROM pages WHERE scanned = 1)
    """)
    connection.commit()
    print("Document word counts updated.")
    connection.close()


if __name__ == "__main__":
    main()
