"""
One-off: download the 6 curated-page files not already in the corpus.

Found by scripts/harvest_curated_pages.py. Sequential, paused, same posture
as download_missing_statements.py since isa.org.jm is production.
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

TERMS = ("busan", "data-report", "dp3", "draft-remp",
        "regional-environmental-charact", "template-for-comments")


def main() -> None:
    connection = sqlite3.connect(str(DB), timeout=30)
    urls = [row[0] for row in connection.execute(
        "SELECT DISTINCT file_url FROM curated_page_documents")
        if any(term in row[0].lower() for term in TERMS)]

    next_key = connection.execute(
        "SELECT COALESCE(MAX(row_key), 0) FROM classified").fetchone()[0] + 1

    for url in urls:
        time.sleep(2)
        response = requests.get(url, headers=HEADERS, timeout=120)
        if response.status_code != 200:
            print(f"FAIL {response.status_code} {url}")
            continue

        blob = response.content
        digest = hashlib.sha256(blob).hexdigest()
        match = re.search(r"\.([a-z0-9]{2,5})$", url.split("?")[0].lower())
        ext = match.group(1) if match else "pdf"
        target = DOWNLOADS / digest[:2] / f"{digest}.{ext}"

        already = connection.execute(
            "SELECT 1 FROM blobs WHERE sha256 = ?", (digest,)).fetchone()
        if not already:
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
            next_key, title, url, ext, len(blob),
            "Protection-of-the-Marine-Environment/REMPs/Northwest-Pacific",
            title, "en", "curated_page"))
        connection.commit()
        print(f"OK {len(blob):,} bytes  {title}")
        next_key += 1

    connection.close()


if __name__ == "__main__":
    main()
