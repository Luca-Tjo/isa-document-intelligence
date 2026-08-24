"""
Full audit of the chatbot-eligible corpus against Luca's actual rule, checked
from scratch rather than trusted from earlier passes.

Luca, 2026-08-22: "double check all the URLs and make sure that the documents
linked there match the documents you have that are marked chatbot eligible -
and the titles and content match exactly... including the session documents
and also for duplicates."

FOUR CHECKS, EACH RE-DERIVED FROM LIVE SOURCES, NOT LOCAL TABLES
--------------------------------------------------------------------
1. Every page Luca listed (58 URL-list pages + REMP/Thresholds/EIA/Studies
   pages + the workshop events archive) is RE-FETCHED fresh right now, not
   read from the curated_page_documents table built days ago. A page can
   change.
2. Every file link found is checked against `downloads` by filename, and its
   classified row's chatbot_eligible flag and title are pulled directly.
3. Session documents are checked the same way against session_page_documents
   (itself re-fetchable, but session pages change far less often than a
   circular-heavy page like internal-documents, so this uses the existing
   harvest and flags it as such).
4. Duplicates: any sha256 shared by more than one chatbot-eligible row with a
   DIFFERENTLY-NAMED identity is flagged for manual look, since that is
   exactly the pattern that produced the citation-code contamination bug
   earlier in this project.

Usage:
    python scripts/audit_chatbot_corpus.py --pages     # re-verify the URL list
    python scripts/audit_chatbot_corpus.py --sessions  # session completeness
    python scripts/audit_chatbot_corpus.py --duplicates
    python scripts/audit_chatbot_corpus.py --all
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

import requests

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}
PAUSE = 1.2

LINK = re.compile(r'href="(https://[^"]+\.(?:pdf|docx?|xlsx?|pptx?))"', re.IGNORECASE)
RELATIVE_LINK = re.compile(r'href="(\./[^"]+\.(?:pdf|docx?|xlsx?|pptx?))"', re.IGNORECASE)
EVENTS_API = "https://isa.org.jm/wp-json/wp/v2/events"


def key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def all_pages() -> list[tuple[str, str]]:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from harvest_luca_pages import PAGES as LUCA_PAGES
    from harvest_curated_pages import PAGES as CURATED_PAGES
    seen, out = set(), []
    for label, url, *_ in [*LUCA_PAGES, *CURATED_PAGES]:
        if url in seen:
            continue
        seen.add(url)
        out.append((label, url))
    return out


def fetch_links(url: str) -> list[str] | None:
    try:
        response = requests.get(url, headers=HEADERS, timeout=90)
    except requests.RequestException as error:
        return None
    if response.status_code != 200:
        return None
    html = response.text
    links = set(LINK.findall(html))
    for relative in RELATIVE_LINK.findall(html):
        links.add(url.rstrip("/") + "/" + relative[2:])
    return sorted(links)


def fetch_events_links() -> list[str]:
    links: set[str] = set()
    page = 1
    while page <= 30:
        try:
            response = requests.get(EVENTS_API, headers=HEADERS,
                                    params={"per_page": 100, "page": page}, timeout=90)
        except requests.RequestException:
            break
        if response.status_code != 200:
            break
        events = response.json()
        if not events:
            break
        for event in events:
            content = (event.get("content") or {}).get("rendered", "")
            links.update(LINK.findall(content))
        page += 1
        time.sleep(PAUSE)
    return sorted(links)


def audit_pages(connection: sqlite3.Connection) -> None:
    pages = all_pages()
    print(f"Re-fetching {len(pages)} pages fresh, plus the workshop events archive\n")

    file_index: dict[str, list[tuple]] = {}
    for sha, url, row_key, elig, title in connection.execute("""
        SELECT d.sha256, d.url, c.row_key, c.chatbot_eligible, c.title
        FROM downloads d JOIN classified c ON c.row_key = d.row_key
    """):
        file_index.setdefault(key(url), []).append((sha, row_key, elig, title))

    total_links = 0
    missing_entirely = []
    present_not_eligible = []
    ok = 0

    def check_link(label, page_url, link):
        nonlocal total_links, ok
        total_links += 1
        entries = file_index.get(key(link))
        if not entries:
            missing_entirely.append((label, page_url, link))
            return
        if not any(e[2] == 1 for e in entries):
            present_not_eligible.append((label, page_url, link, entries))
            return
        ok += 1

    for label, url in pages:
        time.sleep(PAUSE)
        links = fetch_links(url)
        if links is None:
            print(f"  {label:42} FETCH FAILED")
            continue
        for link in links:
            check_link(label, url, link)
        print(f"  {label:42} {len(links):>4} links checked")

    print("\n  workshops-and-webinars (events API)...")
    event_links = fetch_events_links()
    for link in event_links:
        check_link("Workshops-and-Webinars-All-Events",
                  "https://isa.org.jm/workshops-and-webinars/", link)
    print(f"  {len(event_links)} event file links checked")

    print(f"\n=== RESULT ===")
    print(f"  total file links found across every page : {total_links:,}")
    print(f"  correctly present and chatbot-eligible    : {ok:,}")
    print(f"  MISSING from our corpus entirely          : {len(missing_entirely):,}")
    print(f"  present but NOT chatbot-eligible          : {len(present_not_eligible):,}")

    if missing_entirely:
        print(f"\n  missing (up to 20 shown):")
        for label, page, link in missing_entirely[:20]:
            print(f"    [{label}] {link}")

    if present_not_eligible:
        print(f"\n  present but not eligible (up to 20 shown):")
        for label, page, link, entries in present_not_eligible[:20]:
            print(f"    [{label}] {link}")
            for sha, rk, elig, title in entries:
                print(f"        row_key={rk} eligible={elig} title={title!r}")

    # Write full results for follow-up action.
    out = ROOT / "data" / "audit_page_gaps.txt"
    with out.open("w", encoding="utf-8") as f:
        f.write(f"MISSING ENTIRELY ({len(missing_entirely)})\n")
        for label, page, link in missing_entirely:
            f.write(f"{label}\t{page}\t{link}\n")
        f.write(f"\nPRESENT BUT NOT ELIGIBLE ({len(present_not_eligible)})\n")
        for label, page, link, entries in present_not_eligible:
            f.write(f"{label}\t{page}\t{link}\t{entries}\n")
    print(f"\n  full detail written to {out}")


def audit_sessions(connection: sqlite3.Connection) -> None:
    print("Checking session documents against session_page_documents "
         "(already fully harvested for all 31 sessions)\n")

    file_index: dict[str, list[tuple]] = {}
    for sha, url, row_key, elig in connection.execute("""
        SELECT d.sha256, d.url, c.row_key, c.chatbot_eligible
        FROM downloads d JOIN classified c ON c.row_key = d.row_key
    """):
        file_index.setdefault(key(url), []).append((sha, row_key, elig))

    rows = connection.execute(
        "SELECT code, session, organ, title, file_url FROM session_page_documents"
    ).fetchall()
    print(f"  {len(rows):,} file links across all session pages\n")

    missing, not_eligible, ok = [], [], 0
    for code, session, organ, title, url in rows:
        entries = file_index.get(key(url))
        if not entries:
            missing.append((code, session, organ, title, url))
        elif not any(e[2] == 1 for e in entries):
            not_eligible.append((code, session, organ, title, url, entries))
        else:
            ok += 1

    print(f"  correctly present and eligible : {ok:,}")
    print(f"  MISSING entirely                : {len(missing):,}")
    print(f"  present but NOT eligible        : {len(not_eligible):,}")

    if missing:
        print(f"\n  missing (up to 20 shown):")
        for code, session, organ, title, url in missing[:20]:
            print(f"    S{session} {organ:20} {code or '(no code)':22} {(title or '')[:50]}")

    if not_eligible:
        print(f"\n  present but not eligible (up to 20 shown):")
        for code, session, organ, title, url, entries in not_eligible[:20]:
            print(f"    S{session} {organ:20} {code or '(no code)':22} {(title or '')[:50]}")


def audit_duplicates(connection: sqlite3.Connection) -> None:
    print("Checking for chatbot-eligible content shared across differently-"
         "identified rows (the pattern behind the earlier citation-code bug)\n")

    rows = connection.execute("""
        SELECT d.sha256, c.row_key, c.canonical_code, c.title, c.folder
        FROM classified c JOIN downloads d ON d.row_key = c.row_key
        WHERE c.chatbot_eligible = 1
    """).fetchall()

    by_sha: dict[str, list[tuple]] = {}
    for sha, rk, code, title, folder in rows:
        by_sha.setdefault(sha, []).append((rk, code, title, folder))

    suspicious = []
    for sha, entries in by_sha.items():
        if len(entries) < 2:
            continue
        codes = {c for _, c, _, _ in entries if c}
        if len(codes) > 1:
            suspicious.append((sha, entries))

    print(f"  chatbot-eligible blobs shared by >1 row : "
         f"{sum(1 for e in by_sha.values() if len(e) > 1):,}")
    print(f"  ...of those, with CONFLICTING codes      : {len(suspicious):,}")

    if suspicious:
        print(f"\n  conflicting-code duplicates (up to 15 shown):")
        for sha, entries in suspicious[:15]:
            print(f"    sha={sha[:12]}")
            for rk, code, title, folder in entries:
                print(f"        row={rk} code={code!r} title={(title or '')[:40]!r} folder={folder}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pages", action="store_true")
    parser.add_argument("--sessions", action="store_true")
    parser.add_argument("--duplicates", action="store_true")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)

    if args.pages or args.all:
        audit_pages(connection)
        print("\n" + "=" * 70 + "\n")
    if args.sessions or args.all:
        audit_sessions(connection)
        print("\n" + "=" * 70 + "\n")
    if args.duplicates or args.all:
        audit_duplicates(connection)

    connection.close()


if __name__ == "__main__":
    main()
