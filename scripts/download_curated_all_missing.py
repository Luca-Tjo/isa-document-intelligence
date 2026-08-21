"""
Download every curated_page_documents file not already in the corpus.

Generalises the one-off downloaders used for the earlier statement and REMP
gaps into a reusable pass: whatever curated_page_documents has accumulated
(now 58 ISA pages Luca listed on 2026-08-20, plus the earlier REMP/Thresholds/
EIA harvest) is checked against `downloads`, and anything missing is fetched.

isa.org.jm is production. Sequential, paused, and a 404 records a dead link
without standing the run down - only repeated 5xx/network failures do that.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

import requests

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
DOWNLOADS = ROOT / "data" / "downloads"
HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}
PAUSE = 2.0
MAX_FAILURES = 3


def key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def missing(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    held = {key(u) for (u,) in connection.execute("SELECT url FROM downloads")}
    rows = connection.execute(
        "SELECT DISTINCT page_label, file_url FROM curated_page_documents"
    ).fetchall()
    seen, out = set(), []
    for label, url in rows:
        k = key(url)
        if k in held or k in seen:
            continue
        seen.add(k)
        out.append((label, url))
    return out


def main() -> None:
    connection = sqlite3.connect(str(DB), timeout=30)
    targets = missing(connection)
    print(f"{len(targets)} curated files not yet in the corpus\n")

    next_key = connection.execute(
        "SELECT COALESCE(MAX(row_key), 0) FROM classified").fetchone()[0] + 1

    saved = failed = dead = 0
    consecutive = 0
    for index, (label, url) in enumerate(targets, 1):
        if consecutive >= MAX_FAILURES:
            print("\nSTANDING DOWN: three consecutive server/network failures.")
            break

        print(f"[{index}/{len(targets)}] {label}: {url}")
        time.sleep(PAUSE)
        try:
            response = requests.get(url, headers=HEADERS, timeout=120)
        except requests.RequestException as error:
            print(f"    {str(error)[:70]}")
            failed += 1
            consecutive += 1
            continue

        if response.status_code != 200:
            print(f"    HTTP {response.status_code}")
            failed += 1
            if response.status_code >= 500:
                consecutive += 1
            else:
                consecutive = 0
                dead += 1
            continue
        consecutive = 0

        blob = response.content
        digest = hashlib.sha256(blob).hexdigest()
        match = re.search(r"\.([a-z0-9]{2,5})$", key(url))
        ext = match.group(1) if match else "pdf"
        target = DOWNLOADS / digest[:2] / f"{digest}.{ext}"

        if not connection.execute(
                "SELECT 1 FROM blobs WHERE sha256 = ?", (digest,)).fetchone():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            connection.execute(
                "INSERT OR REPLACE INTO blobs "
                "(sha256, bytes, ext, local_path, uploaded) VALUES (?,?,?,?,0)",
                (digest, len(blob), ext,
                 str(target.relative_to(ROOT)).replace("\\", "/")))

        title = url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        connection.execute(
            "INSERT OR REPLACE INTO downloads "
            "(row_key, url, sha256, bytes, status) VALUES (?,?,?,?,'ok')",
            (next_key, url, digest, len(blob)))
        connection.execute("""
            INSERT OR REPLACE INTO classified
            (row_key, title, url, ext, bytes, folder, display_label,
             language, identity_source, chatbot_eligible)
            VALUES (?,?,?,?,?,?,?,?,?,0)""", (
            next_key, title, url, ext, len(blob), "Unsorted", title, "en",
            f"curated_page:{label}"))
        connection.commit()
        print(f"    OK {len(blob):,} bytes")
        saved += 1
        next_key += 1

    print(f"\nsaved {saved}  |  dead links {dead}  |  other failures "
          f"{failed - dead}")
    connection.close()


if __name__ == "__main__":
    main()
