"""
Harvest ISA's session pages — the best ground truth this project has found.

WHY THIS BEATS EVERYTHING ELSE TRIED
------------------------------------
Every identity in this corpus so far was reconstructed: parsed out of filenames,
read from page headers, inferred from patterns. Each route has its own failure
mode, and one of them put a country's submission under the Authority's own
document code.

ISA's session pages simply state the answer. Each page has a tab per organ, and
each row gives the document CODE, its TITLE, and a link per LANGUAGE:

    ISBA/26/LTC/L.1
    Provisional agenda of the Legal and Technical Commission
    AR , CH , EN , ES , FR , RU

The file URL is the join key into our own registry, so a match settles what a
file is beyond argument. 158 distinct codes appear on the 26th session page
alone.

DO NOT READ THESE PAGES WITH A SUMMARISING FETCHER. One reported twice that the
Legal & Technical Commission tab listed no LTC codes. It lists twelve. The tab
content sits inside a hidden `tab-pane` div, which a summariser skips and a raw
fetch does not.

BE CAREFUL: isa.org.jm IS PRODUCTION
------------------------------------
Strictly sequential, a pause between requests, exponential backoff on failure,
and a full stop if the site starts returning errors. Roughly 32 requests total.

Usage:
    python scripts/harvest_session_pages.py --list     # find session URLs only
    python scripts/harvest_session_pages.py            # harvest (resumable)
    python scripts/harvest_session_pages.py --report
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time
from html import unescape
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

INDEX = "https://isa.org.jm/sessions/"
HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}

PAUSE = 2.0            # seconds between requests, deliberately unhurried
MAX_FAILURES = 3       # consecutive failures before standing down entirely

# The tab id says which organ produced the documents inside it.
ORGANS = {
    "assembly": "Assembly",
    "council": "Council",
    "finance": "Finance-Committee",
    "finance-committee": "Finance-Committee",
    "technical": "LTC",
    "legal-technical": "LTC",
    "statements": "Statements",
    "intersessional": "Intersessional",
    "overview": "General",
}

ROW = re.compile(
    r'<div class="views-row">(.*?)(?=<div class="views-row">|</div>\s*</div>\s*</div>)',
    re.S)
CODE = re.compile(r'views-field-title.*?field-content"?>([^<]+)<', re.S)
TITLE = re.compile(r'views-field-body.*?<p>(.*?)</p>', re.S)
LINK = re.compile(r'href="([^"]+\.(?:pdf|docx?|xlsx?))"[^>]*>\s*([A-Za-z]{2})\s*<', re.I)
TAB = re.compile(r'<div class="tab-pane[^"]*"\s+id="([^"]+)"(.*?)(?=<div class="tab-pane|\Z)', re.S)


def clean(value: str) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", value or "")).strip()


def init_db(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS session_page_documents (
            session_url TEXT NOT NULL,
            session     INTEGER,
            organ       TEXT,
            -- Null for statements, which carry no ISBA code.
            code        TEXT,
            title       TEXT,
            language    TEXT NOT NULL,
            file_url    TEXT NOT NULL,
            PRIMARY KEY (file_url, language)
        )""")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS session_page_state (
            session_url TEXT PRIMARY KEY,
            rows_found  INTEGER,
            fetched_at  TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
    connection.commit()


def fetch(url: str, failures: list[int]) -> str | None:
    """One request, with backoff. Returns None when the site is struggling."""
    for attempt in range(3):
        try:
            response = requests.get(url, headers=HEADERS, timeout=90)
            if response.status_code == 200:
                failures[0] = 0
                return response.text
            # 5xx means the site is unhappy; back off hard rather than retry fast.
            if response.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            print(f"    HTTP {response.status_code}")
            break
        except requests.RequestException as error:
            print(f"    {str(error)[:80]}")
            time.sleep(5 * (attempt + 1))
    failures[0] += 1
    return None


def session_urls(html: str) -> list[str]:
    found = re.findall(r'href="(https://(?:www\.)?isa\.org\.jm/sessions/[^"/]+/)"', html)
    # Preserve order, drop the index itself and any duplicates.
    seen, urls = set(), []
    for url in found:
        url = url.replace("://www.", "://")
        if url.rstrip("/") == INDEX.rstrip("/") or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


# The Statements tab is built differently from the document tabs: an <h3> names
# the organ, then a Bootstrap accordion holds one collapsible section per agenda
# item, each containing a <ul> of individual statements.
#
#     <h3>Council</h3>
#       <button>Written Statements on Item 1</button>
#         <div class="accordion-body"><ul><li><a href="...pdf">Germany</a>
#
# Requiring an ISBA code, as the document tabs allow, skipped every one of these.
STATEMENT_ORGAN = re.compile(r"<h3[^>]*>(.*?)</h3>(.*?)(?=<h3[^>]*>|\Z)", re.S)
STATEMENT_ITEM = re.compile(
    r'<button[^>]*>(.*?)</button>(.*?)(?=<div class="accordion-item"|\Z)', re.S)
STATEMENT_LINK = re.compile(r'<li>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S)


def parse_statements(body: str, url: str, session: int | None) -> list[tuple]:
    records = []
    for organ_raw, section in STATEMENT_ORGAN.findall(body):
        organ = clean(organ_raw) or "Statements"
        for item_raw, item_body in STATEMENT_ITEM.findall(section):
            item = clean(item_raw)
            for href, label in STATEMENT_LINK.findall(item_body):
                if not re.search(r"\.(pdf|docx?|xlsx?)$", href, re.I):
                    continue
                speaker = clean(label)
                title = f"{item} – {speaker}" if speaker else item
                # Statements are filed under Statements/{organ}, not the organ
                # itself, so they never mix with that organ's own documents.
                records.append((url, session, f"Statements/{organ}", None,
                                title, "en", href))
    return records


def parse(html: str, url: str) -> list[tuple]:
    session_match = re.search(r"/(\d+)(?:st|nd|rd|th)-session", url)
    session = int(session_match.group(1)) if session_match else None

    records = []
    for tab_id, body in TAB.findall(html):
        organ = ORGANS.get(tab_id.lower(), tab_id)

        if tab_id.lower() == "statements":
            records.extend(parse_statements(body, url, session))
            continue

        for block in ROW.findall(body):
            code_match = CODE.search(block)
            heading = clean(code_match.group(1)) if code_match else ""
            title_match = TITLE.search(block)
            title = clean(title_match.group(1)) if title_match else None

            # Statements carry no ISBA code — the heading IS the title, e.g.
            # "Statement by the delegation of Germany". Requiring an ISBA prefix
            # skipped every one of them, and Luca asked for a Statements folder
            # per session. Keep the row, with a null code.
            if heading.upper().startswith("ISBA"):
                code, row_title = heading, title
            elif heading:
                code, row_title = None, title or heading
            else:
                continue

            for href, language in LINK.findall(block):
                records.append((url, session, organ, code, row_title,
                                language.lower(), href))
    return records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    connection = sqlite3.connect(DB, timeout=30)
    init_db(connection)

    if args.report:
        total, codes, sessions = connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT code), COUNT(DISTINCT session) "
            "FROM session_page_documents").fetchone()
        print(f"  file links   {total:,}")
        print(f"  codes        {codes:,}")
        print(f"  sessions     {sessions:,}")
        print("\n  by organ:")
        for organ, n in connection.execute(
                "SELECT organ, COUNT(DISTINCT code) FROM session_page_documents "
                "GROUP BY organ ORDER BY 2 DESC"):
            print(f"    {organ or '(none)':22} {n:>5,}")
        connection.close()
        return

    failures = [0]
    print(f"Fetching the session index\n")
    index_html = fetch(INDEX, failures)
    if not index_html:
        sys.exit("Could not read the session index.")

    urls = session_urls(index_html)
    print(f"  found {len(urls)} session pages")
    if args.list:
        for url in urls:
            print("   ", url)
        connection.close()
        return

    done = {u for (u,) in connection.execute(
        "SELECT session_url FROM session_page_state")}
    pending = [u for u in urls if u not in done]
    if args.limit:
        pending = pending[:args.limit]
    if done:
        print(f"  {len(done)} already harvested, {len(pending)} to go")

    total_rows = 0
    for index, url in enumerate(pending, 1):
        if failures[0] >= MAX_FAILURES:
            print("\nSTANDING DOWN: three consecutive failures. "
                  "The site may be struggling; try again later.")
            break

        print(f"[{index}/{len(pending)}] {url}")
        time.sleep(PAUSE)
        html = fetch(url, failures)
        if not html:
            continue

        records = parse(html, url)
        connection.executemany(
            "INSERT OR REPLACE INTO session_page_documents "
            "(session_url, session, organ, code, title, language, file_url) "
            "VALUES (?,?,?,?,?,?,?)", records)
        connection.execute(
            "INSERT OR REPLACE INTO session_page_state (session_url, rows_found) "
            "VALUES (?, ?)", (url, len(records)))
        connection.commit()

        codes = len({r[3] for r in records})
        total_rows += len(records)
        print(f"    {codes} codes, {len(records)} file links")

    print(f"\nHarvested {total_rows:,} file links")
    connection.close()


if __name__ == "__main__":
    main()
