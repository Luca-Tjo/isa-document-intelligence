"""
Download the session documents Luca's audit found genuinely missing -
linked from ISA's own session pages, absent from our corpus entirely.

Found by scripts/audit_chatbot_corpus.py --sessions. Sequential, paused,
records a 404 as a dead link rather than standing the run down, same posture
as every other downloader in this project since isa.org.jm is production.
"""
import hashlib
import re
import sqlite3
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
DOWNLOADS = ROOT / "data" / "downloads"
HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}
PAUSE = 2.0
MAX_FAILURES = 3


def main() -> None:
    urls = [line.strip() for line in
           (ROOT / "data" / "missing_session_docs.txt").read_text(encoding="utf-8").splitlines()
           if line.strip()]
    print(f"{len(urls)} session documents to fetch\n")

    connection = sqlite3.connect(str(DB), timeout=30)
    next_key = connection.execute(
        "SELECT COALESCE(MAX(row_key), 0) FROM classified").fetchone()[0] + 1

    saved = dead = failed = 0
    consecutive = 0
    for index, url in enumerate(urls, 1):
        if consecutive >= MAX_FAILURES:
            print("\nSTANDING DOWN: three consecutive server/network failures.")
            break

        print(f"[{index}/{len(urls)}] {url}")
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
            if response.status_code >= 500:
                failed += 1
                consecutive += 1
            else:
                dead += 1
                consecutive = 0
            continue
        consecutive = 0

        blob = response.content
        digest = hashlib.sha256(blob).hexdigest()
        match = re.search(r"\.([a-z0-9]{2,5})$", url.split("?")[0].lower())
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

        # Pull code/session/organ/title straight from session_page_documents
        # so the file lands correctly classified, not in Unsorted.
        meta = connection.execute(
            "SELECT code, session, organ, title FROM session_page_documents "
            "WHERE file_url = ? LIMIT 1", (url,)).fetchone()
        code, session, organ, title = meta or (None, None, None, None)
        organ_folder = {"Assembly": "Assembly", "Council": "Council",
                        "Finance-Committee": "Finance-Committee",
                        "LTC": "Legal-and-Technical-Commission"}.get(
            (organ or "").split("/")[0], "General")
        folder = f"Sessions/Session-{session}/{organ_folder}" if session else "Unsorted"

        connection.execute(
            "INSERT OR REPLACE INTO downloads "
            "(row_key, url, sha256, bytes, status) VALUES (?,?,?,?,'ok')",
            (next_key, url, digest, len(blob)))
        connection.execute("""
            INSERT OR REPLACE INTO classified
            (row_key, title, url, ext, bytes, folder, canonical_code, session,
             display_label, language, identity_source, chatbot_eligible)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,0)""", (
            next_key, title or url.rsplit("/", 1)[-1], url, ext, len(blob),
            folder, code, session, title or code, "en", "session_page"))
        connection.commit()
        print(f"    OK {len(blob):,} bytes -> {folder}")
        saved += 1
        next_key += 1

    print(f"\nsaved {saved}  |  dead links {dead}  |  other failures {failed}")
    connection.close()


if __name__ == "__main__":
    main()
