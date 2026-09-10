"""
Ingest local files into the live corpus - for content that ISA did not
publish on its website, so the normal harvest → download → classify
pipeline has nothing to discover.

Built for the ISA Secretariat's own verbatim session notes, but works for
any local PDF / DOCX / TXT: think meeting notes, internal reports, a
document a delegation emailed you. Runs a self-contained mini-pipeline that
lands the content in exactly the same three places the main pipeline does -
Vectorize (isa-documents-contextual), D1 (chunks + chunks_fts_contextual),
and R2 - so the live chatbot can retrieve and cite it with no further
steps.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
It does not touch data/metadata.sqlite or any of the local catalogue
tables. Those exist to model ISA's *published* corpus; a locally-supplied
file has no place in that model and pretending it does (a fake `downloads`
row with a made-up URL) has caused confusion before. This script writes
only to the live remote stores, keyed by the file's SHA-256, and keeps its
own tiny record of what it has ingested in data/local_ingest_log.sqlite so
re-running it is safe.

SENSITIVITY - READ THIS BEFORE INGESTING VERBATIM NOTES
------------------------------------------------------------
Everything currently in the corpus is public at its source. Verbatim notes
of what delegations said in a closed meeting may not be. Once ingested, the
chatbot will synthesise and quote them to anyone who has the passcode, and
may attribute negotiating positions to named States or people. That is a
policy call, not a technical one - make it deliberately.

MANIFEST
--------
A JSON file: a list of objects, one per file to ingest.

    [
      {
        "file": "verbatim-30th-session-council-day1.pdf",
        "title": "Secretariat verbatim note - 30th session, Council, 7 July 2025",
        "date": "2025-07-07",
        "folder": "Verbatim-Records",
        "tier": "primary",
        "language": "en",
        "code": null
      }
    ]

`file` is relative to the manifest's own directory. `title` becomes the
citation label (no ISBA code, so this is what answers will name). `code` is
almost always null for this kind of content. `tier` defaults to "primary",
`language` to "en".

USAGE
-----
    python scripts/ingest_local_files.py --manifest path/to/manifest.json --plan
    python scripts/ingest_local_files.py --manifest path/to/manifest.json --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402
from build_chunks import chunk_pages  # noqa: E402  (pure function, reused verbatim)

ROOT = Path(__file__).resolve().parent.parent
LOG_DB = ROOT / "data" / "local_ingest_log.sqlite"

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
EMBED_MODEL = "@cf/baai/bge-m3"
CONTEXTUAL_INDEX = "isa-documents-contextual"
R2_BUCKET = "isa-documents"
EMBED_BATCH = 20
PRICE_PER_TOKEN = 0.012 / 1_000_000
CHARS_TO_TOKENS = 0.27

HTTP = requests.Session()
HTTP.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=4, pool_maxsize=8, max_retries=0))

CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}


# --------------------------------------------------------- contextual prefix
# Kept in sync BY HAND with documentRole()/categoryFor() in src/index.js and
# their mirrors in build_contextual_index_full.py / embed_chunks.py.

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
    role_phrase = {"decision": "a decision", "narrative": "a narrative or reporting document",
                   "procedural": "a procedural document", "neutral": "a document"}[role]
    identity = f"{code} (“{title}”)" if code else f'"{title}"'
    return f"This passage is from {identity}, {role_phrase} ({category}) of the International Seabed Authority{date_phrase}."


# --------------------------------------------------------------- extraction

def extract_pages(path: Path) -> list[tuple[int, str]]:
    """Return [(page_no, text)] - mirrors extract_text.py's per-format handling
    for the three formats verbatim notes actually come in."""
    ext = path.suffix.lower().lstrip(".")
    if ext == "pdf":
        try:
            import pdfplumber
        except ImportError:
            sys.exit("pdfplumber not installed. Run: python -m pip install pdfplumber")
        pages = []
        with pdfplumber.open(path) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                pages.append((i, page.extract_text() or ""))
        return pages
    if ext == "docx":
        try:
            import docx
        except ImportError:
            sys.exit("python-docx not installed. Run: python -m pip install python-docx")
        document = docx.Document(str(path))
        return [(1, "\n".join(p.text for p in document.paragraphs))]
    if ext == "txt":
        return [(1, path.read_text(encoding="utf-8", errors="replace"))]
    # A ValueError (not sys.exit): a single odd file - an .xlsx, a .pptx -
    # should be skippable by a batch caller like weekly_update.py, not fatal
    # to the whole run. A missing library above IS still sys.exit, because
    # nothing can proceed until the environment is fixed.
    raise ValueError(f"Unsupported file type: {path.name} (supported: pdf, docx, txt)")


# --------------------------------------------------------------- API calls

def embed(texts, _attempt=0):
    url = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/ai/run/{EMBED_MODEL}"
    try:
        r = HTTP.post(url, headers={"Authorization": f"Bearer {d1.token()}"},
                       json={"text": texts}, timeout=60)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 4:
            raise
        time.sleep(2 ** _attempt)
        return embed(texts, _attempt + 1)
    if r.status_code in (401, 403) and _attempt == 0:
        d1.refresh_token()
        return embed(texts, 1)
    if r.status_code != 200:
        raise RuntimeError(f"embed HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["result"]["data"]


def vectorize_upsert(vectors, _attempt=0):
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/vectorize/v2/indexes/{CONTEXTUAL_INDEX}/upsert")
    body = "\n".join(json.dumps(v) for v in vectors)
    try:
        r = HTTP.post(url, headers={"Authorization": f"Bearer {d1.token()}",
                                     "Content-Type": "application/x-ndjson"},
                       data=body.encode("utf-8"), timeout=60)
    except (requests.ConnectionError, requests.Timeout):
        if _attempt >= 4:
            raise
        time.sleep(2 ** _attempt)
        return vectorize_upsert(vectors, _attempt + 1)
    if r.status_code not in (200, 201, 202):
        raise RuntimeError(f"vectorize upsert HTTP {r.status_code}: {r.text[:200]}")


def r2_put(path: Path, digest: str) -> None:
    ext = path.suffix.lower().lstrip(".")
    key = f"docs/{digest[:2]}/{digest}.{ext}"
    ct = CONTENT_TYPES.get(ext, "application/octet-stream")
    result = subprocess.run(
        ["npx.cmd", "wrangler", "r2", "object", "put", f"{R2_BUCKET}/{key}",
         "--remote", f"--file={path}", f"--content-type={ct}"],
        cwd=ROOT, capture_output=True, text=True,
        # wrangler prints box-drawing characters that a Windows cp1252
        # console pipe cannot decode - a reader-thread UnicodeDecodeError
        # otherwise crashes out even on a fully successful upload.
        encoding="utf-8", errors="replace", timeout=180)
    if result.returncode != 0:
        raise RuntimeError(f"R2 put failed: {(result.stderr or '')[-300:]}")


# --------------------------------------------------------------- log db

def init_log() -> sqlite3.Connection:
    LOG_DB.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(LOG_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ingested (
            doc TEXT PRIMARY KEY, file TEXT, title TEXT, chunks INTEGER,
            ingested_at TEXT
        )
    """)
    conn.commit()
    return conn


def already_in_d1(digest: str) -> bool:
    result = d1.query("SELECT 1 FROM chunks WHERE doc = ? LIMIT 1", [digest])
    try:
        return bool(result["result"][0]["results"])
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------- main flow

def process_file(entry: dict, base_dir: Path, apply: bool, log: sqlite3.Connection) -> int:
    path = (base_dir / entry["file"]).resolve()
    if not path.exists():
        print(f"  ! missing file: {path}")
        return 0

    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    title = entry["title"]
    folder = entry.get("folder") or "Local-Files"
    tier = entry.get("tier") or "primary"
    language = entry.get("language") or "en"
    pubdate = entry.get("date")
    code = entry.get("code")

    if already_in_d1(digest):
        print(f"  = already in corpus, skipping: {title}")
        return 0

    pages = extract_pages(path)
    produced = chunk_pages(pages)
    if not produced:
        print(f"  ! no usable text extracted: {title}")
        return 0

    print(f"  {title}")
    print(f"    {len(pages)} page(s) -> {len(produced)} chunk(s), "
          f"sha256 {digest[:12]}...")
    if not apply:
        chars = sum(len(t) for _, _, t in produced)
        tokens = (chars + len(produced) * 200) * CHARS_TO_TOKENS
        print(f"    ~{tokens:,.0f} embed tokens  (~${tokens * PRICE_PER_TOKEN:.4f})")
        return len(produced)

    prefix = build_prefix(code, title, folder, tier, pubdate)
    chunk_rows = []       # for D1 chunks
    fts_rows = []         # for chunks_fts_contextual
    vectors = []
    for page_no, index, text in produced:
        chunk_id = f"{digest[:20]}:{index}"
        chunk_rows.append((chunk_id, digest, page_no, title, code, folder, language, pubdate, text, tier))
        fts_rows.append((chunk_id, f"{prefix} {text}"))

    # Embed in batches, contextual prefix + text.
    d1.refresh_token()
    for i in range(0, len(produced), EMBED_BATCH):
        batch = produced[i:i + EMBED_BATCH]
        texts = [f"{prefix} {t}" for _, _, t in batch]
        data_vecs = embed(texts)
        for (page_no, index, _), vec in zip(batch, data_vecs):
            vectors.append({
                "id": f"{digest[:20]}:{index}", "values": vec,
                "metadata": {"code": code or "", "label": title[:200]},
            })
    for i in range(0, len(vectors), 500):
        vectorize_upsert(vectors[i:i + 500])

    ins, failed, errs = d1.insert_many(
        "chunks",
        ["chunk_id", "doc", "page", "label", "code", "folder", "language", "pubdate", "text", "tier"],
        chunk_rows)
    if failed:
        print(f"    ! {failed} chunk rows failed: {errs}")
    fins, ffailed, ferrs = d1.insert_many(
        "chunks_fts_contextual", ["chunk_id", "text"], fts_rows)
    if ffailed:
        print(f"    ! {ffailed} FTS rows failed: {ferrs}")

    r2_put(path, digest)

    log.execute(
        "INSERT OR REPLACE INTO ingested (doc, file, title, chunks, ingested_at) VALUES (?,?,?,?,?)",
        (digest, entry["file"], title, ins, time.strftime("%Y-%m-%dT%H:%M:%SZ")))
    log.commit()
    print(f"    done: {ins} chunks -> Vectorize + D1 + R2")
    return ins


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, help="path to the JSON manifest")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not (args.plan or args.apply):
        sys.exit("Pass --plan (dry run) or --apply.")

    manifest_path = Path(args.manifest).resolve()
    entries = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        sys.exit("Manifest must be a JSON list of objects.")
    base_dir = manifest_path.parent

    for e in entries:
        if "file" not in e or "title" not in e:
            sys.exit(f"Every manifest entry needs at least 'file' and 'title': {e}")

    d1.refresh_token()
    log = init_log()

    print(f"{len(entries)} file(s) in manifest\n")
    total = 0
    for e in entries:
        total += process_file(e, base_dir, args.apply, log)
    log.close()

    verb = "would ingest" if args.plan else "ingested"
    print(f"\n{verb} {total:,} chunks across {len(entries)} file(s)")
    if args.plan:
        print("re-run with --apply to write to Vectorize, D1 and R2")


if __name__ == "__main__":
    main()
