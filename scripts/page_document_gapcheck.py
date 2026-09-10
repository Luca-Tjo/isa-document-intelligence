"""
Gap-check: does the corpus have every document ISA links from its content
pages?

The main pipeline discovers documents through ISA's WordPress `documents`
catalogue. Documents linked only from a narrative page (a REMP region
page, the studies/reports page, a workshop event page, the internal-
documents index) are not in that catalogue, so the pipeline never fetches
them. This finds and closes that gap.

FILENAMES LIE - COMPARE CONTENT
------------------------------------
A "missing" URL almost always turns out to be a WordPress re-upload of a
file already in the corpus at a different /wp-content/uploads/YYYY/MM/
path (checked: 1,374 of 1,380 on first analysis). So this does NOT trust
filenames. It fetches every candidate, hashes it, and only ingests when
the SHA-256 is genuinely new to the corpus. A re-upload's URL is recorded
either way, so it is skipped on every later run - the first run is the
slow one, the rest are fast.

WHAT GETS INGESTED
------------------
- SHA already in the corpus  -> record the URL, skip. (the common case)
- New SHA, ISBA code in header -> ingest, tier primary
- New SHA, from a Workshops/Webinars page -> ingest, tier secondary
- New SHA, no code, from a document-listing page -> ingest, tier secondary
- New SHA, filename matches a known third-party standard (US Code, an
  ISO/AS-NZS standard, a national statute PDF) -> NOT ingested, listed in
  the report for a human to judge

Usage:
    python scripts/page_document_gapcheck.py --plan     # fetch + hash + report, no ingest
    python scripts/page_document_gapcheck.py --apply
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402
import ingest_local_files as ilf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
STAGE = ROOT / "data" / "gapcheck_staging"

HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}
PAUSE = 1.2

# Known third-party reference material ISA hosts for context but that is not
# an ISA document. Matched against the filename. Deliberately short and
# specific - anything not matched here is ingested; a wrongly-included
# third-party file is a cheap mistake to undo, a wrongly-excluded ISA
# document is a silent gap.
THIRD_PARTY = re.compile(
    r"uscode|usc[-_]?title|\bukact\b|as[-_]?nzs|\biso[-_]?\d{4,5}\b|"
    r"title30[-_]chap",
    re.IGNORECASE,
)

WORKSHOP_PAGE = re.compile(r"workshop|webinar", re.IGNORECASE)

SESSION_CODE = re.compile(
    r"ISBA[/\-_ ]?(\d{1,2})[/\-_ ]?(LTC|FC|A|C|F)[/\-_ ]?"
    r"(?:(L|CRP|INF|WP)[./\-_ ]?)?(\d+)", re.IGNORECASE)
ST_CODE = re.compile(
    r"/ST[/\-_ ]?(SGB|AI|IC)[/\-_ ]?(\d{4})[/\-_ ]?(\d+)"
    r"(?:[/\-_ ]?(Rev|Add|Corr)\.?\s?(\d+))?", re.IGNORECASE)


def derive_code(text: str) -> str | None:
    m = ST_CODE.search(text or "")
    if m and m.start() <= 300:
        c = f"ISBA/ST/{m.group(1).upper()}/{m.group(2)}/{int(m.group(3))}"
        if m.group(4):
            c += f"/{m.group(4).title()}.{m.group(5)}"
        return c
    m = SESSION_CODE.search((text or "")[:600])
    if m:
        parts = ["ISBA", m.group(1), m.group(2).upper()]
        if m.group(3):
            parts.append(m.group(3).upper())
        parts.append(m.group(4))
        return "/".join(parts)
    return None


def candidate_urls(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(file_url, page_label) for links NOT already fetched (not in downloads
    by URL). One row per URL - if several pages link it, the first label
    wins for tier purposes."""
    rows = conn.execute("""
        SELECT file_url, MIN(page_label) FROM curated_page_documents
        WHERE file_url NOT IN (SELECT url FROM downloads)
        GROUP BY file_url
    """).fetchall()
    return [(r[0], r[1]) for r in rows]


def corpus_has_sha(sha: str) -> bool:
    r = d1.query("SELECT 1 FROM chunks WHERE doc = ? LIMIT 1", [sha])
    try:
        return bool(r["result"][0]["results"])
    except Exception:  # noqa: BLE001
        return False


def record_url(conn: sqlite3.Connection, url: str, sha: str, size: int) -> None:
    """Add a downloads row so this URL is never re-fetched. row_key is
    synthetic and negative - real ones come from classified, these never
    will (page-only documents are not in the catalogue)."""
    rk = conn.execute("SELECT COALESCE(MIN(row_key), 0) - 1 FROM downloads").fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO downloads (row_key, url, sha256, bytes, status, fetched_at) "
        "VALUES (?,?,?,?, 'ok', ?)",
        (rk, url, sha, size, time.strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if not (args.plan or args.apply):
        sys.exit("Pass --plan or --apply.")

    d1.refresh_token()
    STAGE.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    cands = candidate_urls(conn)
    if args.limit:
        cands = cands[:args.limit]
    print(f"{len(cands)} candidate URL(s) not yet fetched\n")

    dupe = new_ingested = third_party = errors = 0
    review: list[str] = []
    log = ilf.init_log() if args.apply else None

    for i, (url, page_label) in enumerate(cands, 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=60)
            time.sleep(PAUSE)
            if r.status_code != 200 or not r.content:
                errors += 1
                continue
            sha = hashlib.sha256(r.content).hexdigest()

            if corpus_has_sha(sha):
                dupe += 1
                if args.apply:
                    record_url(conn, url, sha, len(r.content))
                continue

            name = urlparse(url).path.rsplit("/", 1)[-1]
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else "pdf"
            if THIRD_PARTY.search(name):
                third_party += 1
                review.append(f"THIRD-PARTY (not ingested): {name}  [{page_label}]  {url}")
                if args.apply:
                    record_url(conn, url, sha, len(r.content))
                continue

            local = STAGE / f"{sha}.{ext}"
            local.write_bytes(r.content)

            try:
                pages = ilf.extract_pages(local)
            except ValueError as e:
                review.append(f"UNSUPPORTED TYPE (not ingested): {name} - {e}")
                if args.apply:
                    record_url(conn, url, sha, len(r.content))
                local.unlink(missing_ok=True)
                continue

            code = derive_code(pages[0][1] if pages else "")
            is_workshop = bool(WORKSHOP_PAGE.search(page_label or ""))
            tier = "primary" if (code and not is_workshop) else "secondary"
            title = name.rsplit(".", 1)[0]
            folder = "Workshop-Material" if is_workshop else (
                "Internal-Documents" if code and "/ST/" in code else "Page-Linked-Documents")

            print(f"[{i}/{len(cands)}] NEW: {title[:50]}  code={code or '-'}  tier={tier}")
            if args.apply:
                entry = {"file": str(local), "title": title, "date": None,
                         "folder": folder, "tier": tier, "language": "en", "code": code}
                n = ilf.process_file(entry, local.parent, apply=True, log=log)
                if n:
                    new_ingested += 1
                    record_url(conn, url, sha, len(r.content))
            local.unlink(missing_ok=True)

        except Exception as e:  # noqa: BLE001
            errors += 1
            review.append(f"ERROR: {url} - {str(e)[:140]}")

    if log:
        log.close()
    conn.close()

    print(f"\n--- gap-check {'applied' if args.apply else 'plan'} ---")
    print(f"already in corpus (re-uploads / dupes): {dupe}")
    print(f"genuinely new{' ingested' if args.apply else ''}: {new_ingested}")
    print(f"third-party references skipped: {third_party}")
    print(f"errors / unfetchable: {errors}")
    if review:
        print("\nfor review:")
        for line in review[:40]:
            print(f"  {line}")


if __name__ == "__main__":
    main()
