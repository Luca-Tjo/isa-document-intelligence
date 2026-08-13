"""
Download the statement files ISA lists that we do not hold.

WHY THESE WERE MISSED
---------------------
Completeness was verified against ISA's `documents` post type, which lists
session documents with ISBA codes. Statements have no code and are not in that
catalogue - they live only on the session pages, inside the Statements tab. So
the earlier "only 2 documents missing" was true of what it checked and blind to
this entirely.

45 files across sessions 22, 26 and 27. Checked with and without URL-decoding,
because many carry percent-encoded spaces and accents (`Antigua%20and%20Barbuda`,
`d%C3%A9claration_FR`) and a naive comparison would report false gaps. The count
is 45 either way, so the gap is real.

Statements are NOT chatbot-eligible: they are delegations' words, not the
Authority's. They are browsable and downloadable like everything else.

isa.org.jm is production. Sequential, paused, and stands down on repeated failure.

Usage:
    python scripts/download_missing_statements.py --list
    python scripts/download_missing_statements.py
"""

from __future__ import annotations

import argparse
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


def missing(connection: sqlite3.Connection) -> list[tuple]:
    held = {key(u) for (u,) in connection.execute("SELECT url FROM downloads")}
    rows = connection.execute("""
        SELECT session, organ, title, file_url FROM session_page_documents
        WHERE organ LIKE 'Statements%'""").fetchall()
    seen, out = set(), []
    for session, organ, title, url in rows:
        k = key(url)
        if k in held or k in seen:
            continue
        seen.add(k)
        out.append((session, organ, title, url))
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB, timeout=30)
    targets = missing(connection)
    print(f"{len(targets)} statement files listed by ISA and not held\n")

    if args.list:
        for session, organ, title, url in targets:
            print(f"  S{session:<3} {organ:22} {(title or '')[:52]}")
        connection.close()
        return

    next_key = (connection.execute(
        "SELECT COALESCE(MAX(row_key), 0) FROM classified").fetchone()[0]) + 1

    saved = failed = duplicate = 0
    consecutive = 0
    gone: list[tuple] = []
    for index, (session, organ, title, url) in enumerate(targets, 1):
        if consecutive >= MAX_FAILURES:
            print("\nSTANDING DOWN: three consecutive failures.")
            break

        print(f"[{index}/{len(targets)}] {(title or '')[:56]}")
        time.sleep(PAUSE)
        try:
            response = requests.get(url, headers=HEADERS, timeout=120)
            if response.status_code != 200:
                print(f"    HTTP {response.status_code}")
                failed += 1
                # A 404 means THAT FILE is gone - a dead link on ISA's own site,
                # which is worth recording but says nothing about the server's
                # health. Only 5xx and network errors count toward standing
                # down. Counting 404s stopped an earlier run after three files.
                if response.status_code >= 500:
                    consecutive += 1
                else:
                    consecutive = 0
                    gone.append((session, organ, title, url))
                continue
        except requests.RequestException as error:
            print(f"    {str(error)[:70]}")
            failed += 1
            consecutive += 1
            continue
        consecutive = 0

        blob = response.content
        digest = hashlib.sha256(blob).hexdigest()
        extension = (re.search(r"\.([a-z0-9]{2,5})$", key(url)) or [None, "pdf"])[1]

        target = DOWNLOADS / digest[:2] / f"{digest}.{extension}"
        already = connection.execute(
            "SELECT 1 FROM blobs WHERE sha256 = ?", (digest,)).fetchone()
        if already:
            duplicate += 1
            print("    already held under another name (same content)")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            connection.execute(
                "INSERT OR REPLACE INTO blobs "
                "(sha256, bytes, ext, local_path, uploaded) VALUES (?,?,?,?,0)",
                (digest, len(blob), extension,
                 str(target.relative_to(ROOT)).replace("\\", "/")))

        row_key = next_key
        next_key += 1
        connection.execute(
            "INSERT OR REPLACE INTO downloads "
            "(row_key, url, sha256, bytes, status) VALUES (?,?,?,?,'ok')",
            (row_key, url, digest, len(blob)))
        connection.execute("""
            INSERT OR REPLACE INTO classified
            (row_key, title, url, ext, bytes, folder, display_label, language,
             session, identity_source, chatbot_eligible)
            VALUES (?,?,?,?,?,?,?,?,?,?,0)""", (
            row_key, title, url, extension, len(blob),
            f"Sessions/Session-{session}/{organ}", title, "en", session,
            "session_page"))
        connection.commit()
        saved += 1

    print(f"\nsaved {saved}  |  duplicates {duplicate}  |  failed {failed}")
    print("Not yet uploaded to R2, text-extracted or embedded - those are "
          "separate steps, and embedding costs money.")
    connection.close()


if __name__ == "__main__":
    main()
