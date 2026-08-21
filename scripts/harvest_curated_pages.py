"""
Harvest the small set of documents ISA's own site surfaces directly for REMPs
and studies/workshop reports - the "easily accessible" documents Luca asked
for, as distinct from everything technically in the corpus.

Luca: "Go to the website and browse it and see what is easily accessible...
ultimately I really only need the most relevant documents in my folders for
the AI chat bot not like some random little comment by tonga from 2013 about
some minute thing."

WHAT WAS CHECKED BEFORE BUILDING THIS
------------------------------------------
- The REMP region sub-pages (ccz, northern-mar, indian-ocean, other-regions)
  are mostly narrative text, each linking a handful of key documents directly -
  not an exhaustive list, ISA's own curated set.
- isa.org.jm/the-mining-code/studies-reports-and-workshop-reports/ is a single
  consolidated page linking 30 files: discussion papers, financial studies,
  workshop reports - exactly the kind of material worth prioritising.
- The Workshops-and-webinars page links to ~50+ individual EVENT pages
  spanning 2004-2026, each requiring its own fetch. Checked what they would
  add: workshop REPORTS (the substantive output) are already the
  consolidated page above and already in the corpus via Sessions. Individual
  event pages hold mostly logistics - agendas, participant lists - so were
  not scraped one by one; the yield did not justify it against what the two
  pages here already capture.

Usage:
    python scripts/harvest_curated_pages.py --plan
    python scripts/harvest_curated_pages.py --apply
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
PAUSE = 2.0

PAGES = [
    ("REMP-overview",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/"),
    ("REMP-CCZ",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/ccz/"),
    ("REMP-Northern-MAR",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/northern-mar/"),
    ("REMP-Indian-Ocean",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/indian-ocean/"),
    ("REMP-Other-Regions",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/other-regions/"),
    ("REMP-Standardized-Approach",
     "https://isa.org.jm/protection-of-the-marine-environment/regional-environmental-management-plans/standardized-approach/"),
    ("Studies-Reports-and-Workshop-Reports",
     "https://isa.org.jm/the-mining-code/studies-reports-and-workshop-reports/"),
    ("Environment-Thresholds",
     "https://isa.org.jm/protection-of-the-marine-environment/environment-thresholds/"),
    ("Environmental-Impact-Assessments",
     "https://isa.org.jm/protection-of-the-marine-environment/environmental-impact-assessments/"),
    ("Internal-Documents",
     "https://isa.org.jm/internal-documents/"),
]

LINK = re.compile(r'href="(https://[^"]+\.(?:pdf|docx?|xlsx?))"', re.IGNORECASE)


def init_db(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS curated_page_documents (
            page_label TEXT NOT NULL,
            page_url   TEXT NOT NULL,
            file_url   TEXT NOT NULL,
            PRIMARY KEY (page_label, file_url)
        )""")
    connection.commit()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB), timeout=30)
    init_db(connection)

    total = 0
    for label, url in PAGES:
        time.sleep(PAUSE)
        response = requests.get(url, headers=HEADERS, timeout=90)
        if response.status_code != 200:
            print(f"  {label}: HTTP {response.status_code}")
            continue
        links = sorted(set(LINK.findall(response.text)))
        print(f"  {label:36} {len(links):>3} files")
        total += len(links)
        if args.apply:
            connection.executemany(
                "INSERT OR REPLACE INTO curated_page_documents "
                "(page_label, page_url, file_url) VALUES (?,?,?)",
                [(label, url, link) for link in links])
            connection.commit()

    print(f"\n{total} file links across {len(PAGES)} pages")
    if args.apply:
        print("written to curated_page_documents")
    connection.close()


if __name__ == "__main__":
    main()
