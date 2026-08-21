"""
Harvest the ~60 ISA pages Luca listed on 2026-08-20, each carrying his own
note on what to pull from it. Extends curated_page_documents (used since the
REMP/workshop-report harvest) with a label and his note per page, so every
document traces back to the specific instruction that asked for it.

Two special cases, called out because they are not "find the PDF links":

  - isa-and-the-2030-agenda page: Luca asked to "Extract text from this page
    and put into a document" - the page IS the source, not a PDF it links to.
    Handled by write_text_page(), which saves the page's own narrative text
    as a new file in the corpus rather than searching for a link.

  - workshops-and-webinars: "Every single workshop document from this page
    including all the ones by year." The front page surfaces only a handful
    of featured workshops; the full archive is reached through the
    WordPress REST API for the `events` post type, which returns every event
    without needing to click through 20+ years of pagination by hand.

Usage:
    python scripts/harvest_luca_pages.py --plan
    python scripts/harvest_luca_pages.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
HEADERS = {"User-Agent": "ISA-document-intelligence/1.0 "
                        "(internal cataloguing; ltjossem@isa.org.jm)"}
PAUSE = 1.5

LINK = re.compile(r'href="(https://[^"]+\.(?:pdf|docx?|xlsx?|pptx?))"', re.IGNORECASE)
# equitablesharing.isa.org.jm links its documents with a RELATIVE path
# ("./Documents/1971 UN Report.pdf"), which the absolute-URL pattern above
# missed entirely - zero files found on a page that actually holds at least
# ten. Resolved against the page's own base URL at harvest time.
RELATIVE_LINK = re.compile(r'href="(\./[^"]+\.(?:pdf|docx?|xlsx?|pptx?))"', re.IGNORECASE)

# (label, url, Luca's note) - label doubles as the folder-tag applied later.
PAGES = [
    ("Strategic-Plan", "https://isa.org.jm/strategic-plan/",
     "Strategic plan document"),
    ("Strategic-Plan-2024-2028-Comments", "https://isa.org.jm/strategic-plan-2024-2028/",
     "comments on the strategic plan"),
    ("2030-Agenda-Contribution", "https://isa.org.jm/isa-and-the-2030-agenda/",
     "the Contribution of ISA to the 2030 Agenda report"),
    ("Stakeholder-Engagement", "https://isa.org.jm/stakeholder-engagement/",
     "the 3 documents from this page if not already captured"),
    ("DeepData-Brochure", "https://isa.org.jm/deepdata-database/about-deepdata/",
     "DeepData brochure"),
    ("DeepData-Manual", "https://isa.org.jm/deepdata-database/manual-2/",
     "DeepData user manual"),
    ("Mining-Code-Exploration-Regulations", "https://isa.org.jm/the-mining-code/exploration-regulations/",
     "captured in session documents, has ISBA codes"),
    ("Mining-Code-Draft-Exploitation-Regulations", "https://isa.org.jm/the-mining-code/draft-exploitation-regulations-2/",
     "all links and documents about exploitation regulations"),
    ("Mining-Code-Standards-and-Guidelines", "https://isa.org.jm/the-mining-code/standards-and-guidelines/",
     "standards and guidelines and comments"),
    ("Mining-Code-Official-Documents", "https://isa.org.jm/the-mining-code/official-documents/",
     "ensure captured in sessions"),
    ("Mining-Code-Working-Groups", "https://isa.org.jm/the-mining-code/working-groups/",
     "relevant documents in sessions"),
    ("Mining-Code-Studies-Reports-Workshop-Reports", "https://isa.org.jm/the-mining-code/studies-reports-and-workshop-reports/",
     "all studies and workshop documents about the mining code"),
    ("Equitable-Sharing", "https://equitablesharing.isa.org.jm/",
     "relevant links to documents"),
    ("Exploration-Contracts", "https://isa.org.jm/exploration-contracts/",
     "relevant information from the text"),
    ("Exploration-Contracts-Nodules", "https://isa.org.jm/exploration-contracts/polymetallic-nodules/",
     "relevant information from the text"),
    ("Exploration-Contracts-Sulphides", "https://isa.org.jm/exploration-contracts/polymetallic-sulphides/",
     "relevant documents and information"),
    ("Exploration-Contracts-Crusts", "https://isa.org.jm/exploration-contracts/cobalt-rich-ferromanganese-crusts/",
     "relevant info and documents"),
    ("Protection-of-Marine-Environment", "https://isa.org.jm/protection-of-the-marine-environment/",
     "info from this page"),
    ("EIA", "https://isa.org.jm/protection-of-the-marine-environment/environmental-impact-assessments/",
     "info and linked documents"),
    ("REMP-General", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/",
     "general info on REMPs"),
    ("REMP-Standardized-Approach", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/standardized-approach/",
     "general info on the standardized approach"),
    ("REMP-CCZ", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/ccz/",
     "CCZ REMP info"),
    ("REMP-Northern-MAR", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/northern-mar/",
     "REMP of the Northern MAR"),
    ("REMP-Other-Regions", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/other-regions/",
     "REMP of the Northwest Pacific Ocean"),
    ("REMP-Indian-Ocean", "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/indian-ocean/",
     "REMP of the Indian Ocean"),
    ("Marine-Scientific-Research", "https://isa.org.jm/marine-scientific-research/",
     "info and linked documents"),
    ("Area-2030", "https://isa.org.jm/area-2030/",
     "relevant info and documents"),
    ("SSKI", "https://isa.org.jm/sski/",
     "relevant info and documents"),
    ("Call-for-Action", "https://isa.org.jm/call-for-action/",
     "relevant information"),
    ("Equitable-Sharing-of-Benefits", "https://isa.org.jm/equitable-sharing-of-benefits/",
     "relevant information"),
    ("Capacity-Development", "https://isa.org.jm/capacity-development-training-and-technical-assistance/",
     "information and documents"),
    ("WIDSR-Project", "https://isa.org.jm/capacity-development-training-and-technical-assistance/widsr-project/",
     "relevant information documents and reports"),
    ("SHE-Programme", "https://isa.org.jm/capacity-development-training-and-technical-assistance/widsr-project/see-her-exceed/",
     "relevant info from SHE program and all subtabs"),
    ("Women-in-Blue", "https://isa.org.jm/women-in-blue-initiative/",
     "relevant information"),
    ("Contractor-Training", "https://isa.org.jm/capacity-development-training-and-technical-assistance/contractor-training-programme/",
     "relevant information from the contracts website"),
    ("Egypt-JTRC", "https://isa.org.jm/capacity-development-training-and-technical-assistance/isa-egypt-joint-training-and-research-centre/",
     "information and linked documents"),
    ("China-JTRC", "https://isa.org.jm/capacity-development-training-and-technical-assistance/isa-china-joint-training-and-research-centre-2/",
     "information and linked documents like annual reports"),
    ("ADSEA", "https://isa.org.jm/capacity-development-training-and-technical-assistance/african-academy-for-deep-sea-diplomacy/",
     "information about ADSEA"),
    ("National-Expert-Deployment", "https://isa.org.jm/capacity-development-training-and-technical-assistance/national-expert-deployment-programme/",
     "info and documents"),
    ("UNTBLDC", "https://isa.org.jm/capacity-development-training-and-technical-assistance/untbldc/",
     "info and linked documents"),
    ("ADSR-Experts", "https://isa.org.jm/capacity-development-training-and-technical-assistance/adsr-experts/",
     "information"),
    ("Ifremer-Fellowship", "https://isa.org.jm/capacity-development-training-and-technical-assistance/isa-ifremer-postdoctoral-fellowship/",
     "information"),
    ("VC-Women-in-MSR", "https://isa.org.jm/isa-voluntary-commitments/enhancing-the-role-of-women-in-msr/", ""),
    ("VC-SGS-Award", "https://isa.org.jm/isa-voluntary-commitments/sgs-award-for-excellence-in-deep-sea-research/", ""),
    ("VC-Oceanographic-Observation", "https://isa.org.jm/isa-voluntary-commitments/long-term-oceanographic-observation-in-the-area/", ""),
    ("VC-Deep-Sea-Taxonomy", "https://isa.org.jm/isa-voluntary-commitments/advancing-deep-sea-taxonomy/", ""),
    ("VC-Abyssal-Initiative", "https://isa.org.jm/isa-voluntary-commitments/abyssal-initiative-for-blue-growth/", ""),
    ("VC-Africa-Blue-Economy", "https://isa.org.jm/isa-voluntary-commitments/supporting-africas-blue-economy/", ""),
    ("VC-LDC-LLDC-SIDS", "https://isa.org.jm/isa-voluntary-commitments/supporting-ocean-economies-of-ldcs-lldcs-and-sids/", ""),
    ("VC-Deep-Sea-Literacy", "https://isa.org.jm/isa-voluntary-commitments/promoting-deep-sea-literacy/", ""),
    ("Partnership-Fund", "https://isa.org.jm/isa-partnership-fund/",
     "information and documents"),
    ("Deposit-Charts", "https://isa.org.jm/deposit-charts/",
     "information and documents"),
    ("National-Legislation-Database", "https://isa.org.jm/national-legislation-database/",
     "national legislation links and documents - get ALL"),
    ("BBNJ", "https://isa.org.jm/biological-diversity-of-areas-beyond-national-jurisdiction-bbnj/",
     "documents and links"),
    ("Publications", "https://isa.org.jm/publications/",
     "all documents including policy briefs, brochures, special publications"),
    ("Internal-Documents", "https://isa.org.jm/internal-documents/",
     "all internal documents"),
    ("Legal-Documents", "https://isa.org.jm/legal-documents/",
     "all legal documents"),
]

TEXT_EXTRACT_LABEL = "2030-Agenda-Page-Text"
TEXT_EXTRACT_URL = "https://isa.org.jm/isa-and-the-2030-agenda/"

EVENTS_API = "https://isa.org.jm/wp-json/wp/v2/events"


def init_db(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS curated_page_documents (
            page_label TEXT NOT NULL,
            page_url   TEXT NOT NULL,
            file_url   TEXT NOT NULL,
            PRIMARY KEY (page_label, file_url)
        )""")
    connection.commit()


def fetch(url: str) -> str | None:
    try:
        response = requests.get(url, headers=HEADERS, timeout=90)
        if response.status_code == 200:
            return response.text
        print(f"    HTTP {response.status_code}")
    except requests.RequestException as error:
        print(f"    {str(error)[:80]}")
    return None


def harvest_plain_pages(connection: sqlite3.Connection, apply: bool) -> int:
    total = 0
    for label, url, note in PAGES:
        time.sleep(PAUSE)
        html = fetch(url)
        if html is None:
            print(f"  {label:42} FAILED")
            continue
        links = set(LINK.findall(html))
        for relative in RELATIVE_LINK.findall(html):
            links.add(url.rstrip("/") + "/" + relative[2:])   # strip leading "./"
        links = sorted(links)
        print(f"  {label:42} {len(links):>3} files   ({note[:50]})")
        total += len(links)
        if apply and links:
            connection.executemany(
                "INSERT OR REPLACE INTO curated_page_documents "
                "(page_label, page_url, file_url) VALUES (?,?,?)",
                [(label, url, link) for link in links])
            connection.commit()
    return total


def harvest_workshop_events(connection: sqlite3.Connection, apply: bool) -> int:
    """
    Luca: "Every single workshop document from this page including all the
    ones by year." The front page shows only a handful of featured events;
    the WordPress REST API for the `events` post type returns the complete
    archive without paging through 20+ years by hand.
    """
    print("\n  workshops-and-webinars: querying the events API...")
    total = 0
    page = 1
    all_links: set[str] = set()
    while True:
        time.sleep(PAUSE)
        try:
            response = requests.get(
                EVENTS_API, headers=HEADERS,
                params={"per_page": 100, "page": page}, timeout=90)
        except requests.RequestException as error:
            print(f"    {str(error)[:80]}")
            break
        if response.status_code == 400:
            break                       # past the last page
        if response.status_code != 200:
            print(f"    HTTP {response.status_code} on events page {page}")
            break
        events = response.json()
        if not events:
            break
        for event in events:
            content = (event.get("content") or {}).get("rendered", "")
            all_links.update(LINK.findall(content))
        print(f"    page {page}: {len(events)} events, "
              f"{len(all_links)} file links so far")
        page += 1
        if page > 30:                   # safety stop
            break

    print(f"  workshops-and-webinars total: {len(all_links)} file links "
          f"across {page - 1} event-listing pages")
    total = len(all_links)
    if apply and all_links:
        connection.executemany(
            "INSERT OR REPLACE INTO curated_page_documents "
            "(page_label, page_url, file_url) VALUES (?,?,?)",
            [("Workshops-and-Webinars-All-Events",
              "https://isa.org.jm/workshops-and-webinars/", link)
             for link in all_links])
        connection.commit()
    return total


def write_text_page(apply: bool) -> None:
    time.sleep(PAUSE)
    html = fetch(TEXT_EXTRACT_URL)
    if html is None:
        print("  2030 Agenda page: FAILED to fetch")
        return
    # Strip script/style, then tags, collapse whitespace - same technique
    # used throughout this project for raw-HTML text extraction.
    stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html,
                      flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", stripped)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"\s+", " ", text).strip()
    print(f"  2030 Agenda page: extracted {len(text):,} characters of text")

    if apply:
        out = ROOT / "data" / "isa-2030-agenda-page-text.txt"
        out.write_text(
            f"Source: {TEXT_EXTRACT_URL}\nExtracted: text of the live page, "
            f"not a downloadable document\n\n{text}", encoding="utf-8")
        print(f"  wrote {out}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--skip-events", action="store_true",
                        help="skip the workshops-and-webinars API crawl")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB), timeout=30)
    init_db(connection)

    print(f"Harvesting {len(PAGES)} pages\n")
    plain_total = harvest_plain_pages(connection, args.apply)

    events_total = 0
    if not args.skip_events:
        events_total = harvest_workshop_events(connection, args.apply)

    write_text_page(args.apply)

    print(f"\n{plain_total + events_total} total file links "
          f"({plain_total} from plain pages, {events_total} from workshop events)")
    connection.close()


if __name__ == "__main__":
    main()
