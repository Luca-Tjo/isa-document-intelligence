"""
Work out what a document IS by reading it, not by looking at its filename.

WHY
---
Every folder rule in this project so far was built from filenames and title
patterns, which is exactly why the structure is a mess: `PEW_1` and `nauru_2`
tell you nothing, and `Netherlands` tells you a country, not a subject. The full
text of all 171,667 pages is already extracted and sitting in `pages`. Use it.

WHAT IT DECIDES
---------------
For each document, from its own words:

  kind             what the document IS, in ISA's own vocabulary
  is_official      is this a document the Authority published, or something
                   sent TO the Authority by someone else
  responds_to      the ISBA code this document answers, comments on or amends
  relationship     HOW it relates to that code - and crucially this includes
                   `mentions_only`

That last field exists because of a specific correction from Luca: "not all
documents that reference the file have to do with it." A document quoting a code
once in a footnote is not a comment on it, and filing it under that document
would be wrong. Only `comments_on`, `proposes_amendment_to` and `responds_to`
justify filing a document alongside the one it discusses.

CATEGORIES ARE ISA'S, NOT OURS
------------------------------
`kind` is drawn from ISA's own post types, and the mineral and publication
categories from their taxonomies, both harvested into `cms_terms`. Matching
their vocabulary means a colleague recognises the structure instead of learning
ours.

Usage:
    python scripts/classify_by_content.py --sample 25   # verify quality first
    python scripts/classify_by_content.py --demoted     # the 767 with relates_to
    python scripts/classify_by_content.py --all
    python scripts/classify_by_content.py --report
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
from urllib.parse import unquote

from ai_enrich import MAX_CHARS, ask, refresh_token, wrangler_token

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
WORKERS = 6

# ISA's own post types, plus the distinctions their taxonomies imply.
KINDS = [
    ("official_document",
     "a document the Authority itself issued - decision, report of the "
     "Secretary-General, agenda, draft regulations, statement of the President"),
    ("member_state_submission",
     "comments, proposals or a position sent to the Authority BY a State"),
    ("stakeholder_comment",
     "comments sent BY an observer, NGO, academic body or industry group"),
    ("contractor_submission",
     "a report or application from a contractor holding an exploration contract"),
    ("statement_or_speech", "a delivered statement, intervention or speech"),
    ("workshop_report", "the report or proceedings of a workshop"),
    ("technical_study", "a technical study, discussion paper or policy brief"),
    ("environmental_document",
     "a REMP, environmental impact assessment, or environmental threshold"),
    ("administrative",
     "internal administration - staff rules, budget forms, nomination forms"),
    ("correspondence", "a letter or note verbale"),
    ("other", "none of the above"),
]

RELATIONSHIPS = [
    ("comments_on", "this document's PURPOSE is to comment on that document"),
    ("proposes_amendment_to", "it proposes changes to that document's text"),
    ("responds_to", "it answers a request or invitation made in that document"),
    ("supersedes", "it is a later revision of that document"),
    ("mentions_only",
     "the code appears only as a passing citation or in a footnote - the "
     "document is NOT about it"),
    ("none", "no other document is referenced"),
]

PROMPT = """You are cataloguing documents of the International Seabed Authority.

Read the text and reply with ONLY a JSON object, no other words.

The file is named: {filename}
{known}

{{
  "kind": one of the kind values listed below,
  "origin": "internal" if the AUTHORITY itself produced this document, or
            "external" if it came from outside the Authority,
  "subject": a short phrase, at most 12 words, saying what it is about,
  "responds_to": the ISBA document code this text comments on, amends or
                 answers, copied exactly as printed, or null,
  "relationship": one of the relationship values below,
  "submitter": the State, organisation or company that produced it, or null if
               the Authority produced it,
  "confidence": "high", "medium" or "low"
}}

kind must be exactly one of:
{kinds}

relationship must be exactly one of:
{relationships}

Rules:
- "internal" means the Authority produced it: session documents, decisions,
  reports of the Secretary-General, draft regulations, REMPs, workshop reports,
  technical studies. These are the Authority's own record.
- "external" means it came from outside: a State's comments on a draft
  regulation, an NGO's submission, a contractor's report, an academic response.
  Anything sent TO the Authority is external, even when the Authority later
  circulates it.
- The TEXT is the main evidence. The filename is a secondary clue and often
  names the sender when the text does not: "Baseline environmental data template
  (Finland)" was submitted by Finland even though the page itself is a blank ISA
  template. Use it, but never let it override what the text plainly says.
- Many of these are ISA templates FILLED IN by someone else. The heading will be
  ISA's; the substance is the sender's. Such a document is "external", and the
  submitter is whoever filled it in, not the Authority.
- A document that merely cites a code in passing is "mentions_only". Only use
  "comments_on" or "proposes_amendment_to" when responding to that document is
  the point of this one.
- Never invent a code. If none is printed, use null.
- Reply in English even when the document is not.

Document text:
---
{text}
---"""


def build_prompt(text: str, filename: str, known_code: str | None) -> str:
    # State what is already known rather than asking the model to rediscover it.
    # In the first sample it called ISA's own LTC guidelines "external" and put
    # a document code in the submitter field; both are avoidable by telling it
    # what the catalogue already proves.
    known = (f"ISA's own catalogue lists this as document {known_code}, so the "
             f"Authority published it and origin is \"internal\".\n"
             if known_code else
             "ISA's catalogue does not list this as one of its own documents.\n")
    return PROMPT.format(
        filename=filename or "(no filename)",
        known=known,
        kinds="\n".join(f"  - {k}: {d}" for k, d in KINDS),
        relationships="\n".join(f"  - {r}: {d}" for r, d in RELATIONSHIPS),
        text=text[:MAX_CHARS])


VALID_KINDS = {k for k, _ in KINDS}
VALID_RELATIONSHIPS = {r for r, _ in RELATIONSHIPS}


def url_key(url: str) -> str:
    """Last path segment, decoded and lowercased — how our URLs match ISA's."""
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def init_db(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS content_classification (
            sha256       TEXT PRIMARY KEY,
            kind         TEXT,
            origin       TEXT,          -- 'internal' (ISA produced) or 'external'
            subject      TEXT,
            responds_to  TEXT,
            relationship TEXT,
            submitter    TEXT,
            confidence   TEXT,
            error        TEXT,
            classified_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
    # Migrate a table created before `origin` existed, rather than dropping it
    # and losing work already paid for.
    columns = {r[1] for r in connection.execute(
        "PRAGMA table_info(content_classification)")}
    if "origin" not in columns:
        connection.execute(
            "ALTER TABLE content_classification ADD COLUMN origin TEXT")
    connection.commit()


def targets(connection: sqlite3.Connection, scope: str, limit: int | None):
    """Documents to classify, with their first two pages of text."""
    where = {
        "demoted": "WHERE c.relates_to IS NOT NULL AND c.relates_to != ''",
        "all": "WHERE c.folder != '_Excluded'",
    }[scope]

    # A code from the catalogue or the filename PROVES the Authority published
    # the document; a code read from body text proves nothing. ISA's own session
    # pages are the strongest evidence of all — they simply state the answer.
    rows = connection.execute(f"""
        SELECT d.sha256, c.title, d.url,
               MAX(CASE WHEN c.identity_source IN ('catalogue', 'filename_code')
                        THEN c.canonical_code END) AS trusted_code
        FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        {where}
          -- Only SUCCESSFUL rows are skipped. A failure is recorded so it can
          -- be seen and counted, but it must be retried on the next run;
          -- excluding every row that exists would have silently abandoned the
          -- 7,569 documents lost to connection exhaustion.
          AND d.sha256 NOT IN (SELECT sha256 FROM content_classification
                               WHERE error IS NULL)
        GROUP BY d.sha256
    """).fetchall()

    # ISA's session pages, matched on filename. Done here rather than in SQL:
    # the URLs need decoding and last-segment extraction, which SQLite cannot
    # do without a user-defined function.
    site = {}
    for code, organ, file_url in connection.execute(
            "SELECT code, organ, file_url FROM session_page_documents"):
        site[url_key(file_url)] = (code, organ)

    out = []
    for sha, title, url, trusted_code in rows:
        site_code, site_organ = site.get(url_key(url), (None, None))
        out.append((sha, title, trusted_code or site_code, site_organ))
    return out[:limit] if limit else out


def page_text_for(connection: sqlite3.Connection, sha: str) -> str:
    """
    The opening pages, plus a sample from further in.

    Reading only pages 1-2 made every filled-in review template look identical:
    Sweden, Finland, Ifremer and the United States all came back as "Template
    for the review of draft standards and guidelines", because that is ISA's
    boilerplate heading and the substance each of them wrote begins later.
    """
    rows = connection.execute(
        "SELECT page_no, text FROM pages WHERE sha256 = ? ORDER BY page_no",
        (sha,)).fetchall()
    if not rows:
        return ""

    opening = "\n".join(r[1] or "" for r in rows[:2]).strip()
    if len(rows) <= 3:
        return opening

    # Two samples from the body, at roughly a third and two thirds through.
    middle = []
    for fraction in (0.34, 0.67):
        index = min(len(rows) - 1, max(2, int(len(rows) * fraction)))
        page_no, text = rows[index]
        if text:
            middle.append(f"[page {page_no}]\n{text[:1200]}")

    return (opening + "\n\n" + "\n\n".join(middle)).strip()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int)
    parser.add_argument("--demoted", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB, timeout=30)
    init_db(connection)

    if args.report:
        for row in connection.execute("""
            SELECT kind, COUNT(*) n,
                   SUM(CASE WHEN origin='internal' THEN 1 ELSE 0 END) internal
            FROM content_classification WHERE error IS NULL
            GROUP BY kind ORDER BY n DESC"""):
            print(f"  {row[0] or '(none)':26} {row[1]:>6,}  "
                  f"internal={row[2] or 0:,}  external={row[1]-(row[2] or 0):,}")
        print()
        for row in connection.execute("""
            SELECT relationship, COUNT(*) n FROM content_classification
            WHERE error IS NULL GROUP BY relationship ORDER BY n DESC"""):
            print(f"  {row[0] or '(none)':26} {row[1]:>6,}")
        connection.close()
        return

    scope = "all" if args.all else "demoted"
    rows = targets(connection, scope, args.sample)
    if not rows:
        print("Nothing to classify.")
        connection.close()
        return

    print(f"Reading {len(rows):,} documents ({scope})\n")

    # Read every page up front, on THIS thread. A SQLite connection cannot be
    # used from more than one thread, and the workers only need to make HTTP
    # calls - there is no reason for them to touch the database at all.
    print("  loading page text...")
    documents = [(sha, title, code, organ, page_text_for(connection, sha))
                 for sha, title, code, organ in rows]

    refresh_token()

    def work(document):
        sha, title, known_code, organ, text = document
        if not text:
            return sha, known_code, None, 0, 0, "no extracted text"
        parsed, tokens_in, tokens_out, error = ask(
            wrangler_token(), build_prompt(text, title, known_code))
        return sha, known_code, parsed, tokens_in, tokens_out, error

    done = failed = 0
    total_in = total_out = 0
    progress = tqdm(total=len(rows), unit="doc", ncols=80)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(work, d) for d in documents]
        for future in as_completed(futures):
            sha, known_code, parsed, tokens_in, tokens_out, error = future.result()
            total_in += tokens_in
            total_out += tokens_out
            if error or not parsed:
                connection.execute(
                    "INSERT OR REPLACE INTO content_classification "
                    "(sha256, error) VALUES (?, ?)", (sha, error or "no reply"))
                failed += 1
            else:
                kind = parsed.get("kind")
                relationship = parsed.get("relationship")
                origin = str(parsed.get("origin") or "").lower().strip()

                # WHAT IS ALREADY KNOWN WINS.
                #
                # Luca: "for those ~9800 documents use what is already there as
                # default". If ISA's catalogue, the filename, or ISA's own
                # session page says this is a published ISA document, that is
                # settled and the model does not get a vote. It is still asked,
                # because its SUBJECT is what the new folder tree is built from
                # — but it cannot contradict the record.
                if known_code:
                    origin = "internal"
                    if kind not in ("official_document", "workshop_report",
                                    "technical_study", "environmental_document"):
                        kind = "official_document"
                    # A published ISA document is not a comment on anything.
                    if relationship in ("comments_on", "proposes_amendment_to"):
                        relationship = "mentions_only"
                    submitter_override = None
                else:
                    submitter_override = parsed.get("submitter") or None
                connection.execute("""
                    INSERT OR REPLACE INTO content_classification
                    (sha256, kind, origin, subject, responds_to,
                     relationship, submitter, confidence, error)
                    VALUES (?,?,?,?,?,?,?,?,NULL)""", (
                    sha,
                    kind if kind in VALID_KINDS else None,
                    origin if origin in ("internal", "external") else None,
                    (parsed.get("subject") or None),
                    (None if known_code else (parsed.get("responds_to") or None)),
                    relationship if relationship in VALID_RELATIONSHIPS else None,
                    submitter_override,
                    parsed.get("confidence"),
                ))
                done += 1
            connection.commit()
            progress.update(1)
            progress.set_postfix(ok=done, fail=failed, refresh=False)
    progress.close()

    print(f"\nClassified {done:,}  |  failed {failed:,}")

    # Measured, not estimated. Luca must approve spending, and an approval is
    # only meaningful if the figure it rests on came from a real run.
    if done:
        remaining = connection.execute(
            "SELECT COUNT(*) FROM blobs WHERE sha256 NOT IN "
            "(SELECT sha256 FROM content_classification)").fetchone()[0]
        print(f"\nTOKENS USED   {total_in:,} in  |  {total_out:,} out")
        print(f"  per document  {total_in/done:,.0f} in  |  {total_out/done:,.0f} out")
        print(f"\nTO CLASSIFY THE REMAINING {remaining:,} DOCUMENTS:")
        print(f"  approximately {remaining*total_in/done/1e6:,.1f}M tokens in, "
              f"{remaining*total_out/done/1e6:,.1f}M out")
        print("  check this against Cloudflare's Workers AI billing before "
              "running it")
    connection.close()


if __name__ == "__main__":
    main()
