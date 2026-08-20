"""
Build the folder tree from what documents ARE, not what they are called.

EVIDENCE ORDER — most authoritative first
-----------------------------------------
1. ISA's own session pages. They state the session and the organ outright. No
   inference beats this.
2. A genuine relationship to another document. A comment on ISBA/25/C/WP.1 is
   filed WITH ISBA/25/C/WP.1, which is what Luca asked for on 2026-08-13.
   `mentions_only` does NOT qualify - 1,972 documents cite a code without being
   about it, and filing on the citation alone is the error that put a country's
   submission under the Authority's own code.
3. The SUBJECT the classifier read out of the document.

Rules run over the SUBJECT, a clean twelve-word phrase describing what the
document is about. That is the whole difference from the old classifier, which
ran keyword rules over filenames like `PEW_1` and `nauru_2` and produced the mess
this replaces.

WHAT IT IS beats WHAT IT IS ABOUT. A statement by the Secretary-General on
environmental management belongs in Statements, not Environmental - the subject
stays findable through search and collections.

Technical Studies are deliberately NOT assigned here. The `technical_study` kind
is a catch-all: 1,715 of 2,966 came back as external, which is implausible for a
category that is normally ISA's own, and ISA-Technical-Study-32 is among them.
They are matched by title against ISA's numbered series separately.

Nothing is moved. Proposals are written to `folder_proposal` for review.

Usage:
    python scripts/build_folders.py --plan      # counts per folder
    python scripts/build_folders.py --tree      # the tree, with depth
    python scripts/build_folders.py --sample Unsorted   # what lands where
    python scripts/build_folders.py --apply     # write classified.folder
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# Organs, as ISA labels its own session tabs.
ORGAN_FOLDER = {
    "Assembly": "Assembly",
    "Council": "Council",
    "Finance-Committee": "Finance-Committee",
    "LTC": "Legal-and-Technical-Commission",
    "General": "General",
    "Intersessional": "Intersessional-Work",
}

# REMP regions, as ISA names them. Luca asked for a subfolder per region even
# where a region holds only a few documents.
REGIONS = [
    (r"clarion|clipperton|\bccz\b", "Clarion-Clipperton-Zone"),
    (r"mid-?atlantic", "Mid-Atlantic-Ridge"),
    (r"north-?west(ern)? pacific", "Northwest-Pacific"),
    (r"indian ocean", "Indian-Ocean"),
    (r"south(ern)? atlantic", "South-Atlantic"),
    (r"pacific", "Pacific-Ocean"),
]

# ISA's own contractor-category taxonomy.
MINERALS = [
    (r"polymetallic nodule|nodule", "Polymetallic-Nodules"),
    (r"polymetallic sulphide|sulphide|sulfide", "Polymetallic-Sulphides"),
    (r"cobalt|ferromanganese|crust", "Cobalt-Rich-Ferromanganese-Crusts"),
]

# Subject rules, in priority order. First match wins, so the specific must come
# before the general: an EIA mentions "environment" and a REMP mentions "plan".
SUBJECT_RULES = [
    (r"regional environmental management plan|\bremp\b",
     "Protection-of-the-Marine-Environment/REMPs"),
    (r"environmental impact (assessment|statement)|\beia\b|\beis\b",
     "Protection-of-the-Marine-Environment/Environmental-Impact-Assessments"),
    (r"environmental threshold|threshold",
     "Protection-of-the-Marine-Environment/Environmental-Thresholds"),
    (r"environmental (management|monitoring|baseline|protection)",
     "Protection-of-the-Marine-Environment/General"),

    (r"draft regulation|exploitation regulation|draft exploitation",
     "Mining-Code/Draft-Exploitation-Regulations"),
    (r"exploration regulation|regulations on prospecting",
     "Mining-Code/Exploration-Regulations"),
    (r"standard.{0,12}and guideline|\bstandards\b|\bguidelines\b",
     "Mining-Code/Standards-and-Guidelines"),
    (r"recommendation.{0,20}(contractor|guidance)",
     "Mining-Code/Recommendations-and-Guidance"),

    (r"training|capacity (development|building)|fellowship|internship|scholarship",
     "Capacity-Development-and-Training"),
    (r"workshop|seminar|webinar", "Workshops"),
    (r"marine scientific research|deep-?sea research|scientific research",
     "Marine-Scientific-Research"),
    (r"exploration contract|plan of work|contractor|application for approval",
     "Exploration-Contracts"),

    (r"budget|financ|audit|contribution|staff regulation|staff rule|"
     r"human resource|procurement|pension",
     "Internal-and-Administrative"),
    (r"headquarters agreement|privileges and immunities|protocol|legal opinion|"
     r"rules of procedure|unclos|law of the sea",
     "Legal-and-Governing-Texts"),
    (r"\bmap\b|cartograph|geographic coordinates|area boundar",
     "Data-and-Maps"),
    (r"observer status|accreditation", "Observer-Applications"),
    (r"election|membership|credential|nomination",
     "Membership-and-Elections"),
]

KIND_FALLBACK = {
    "statement_or_speech": "Statements-and-Speeches",
    "workshop_report": "Workshops",
    "correspondence": "Correspondence",
    "contractor_submission": "Exploration-Contracts",
    "administrative": "Internal-and-Administrative",
    "environmental_document": "Protection-of-the-Marine-Environment/General",
    "member_state_submission": "Member-and-Stakeholder-Submissions",
    "stakeholder_comment": "Member-and-Stakeholder-Submissions",
}


def url_key(url: str) -> str:
    name = (url or "").split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return unquote(name).lower()


def slug(value: str, limit: int = 48) -> str:
    value = re.sub(r"[^A-Za-z0-9]+", "-", (value or "").strip())
    return re.sub(r"-+", "-", value).strip("-")[:limit] or "Unnamed"


def code_slug(code: str) -> str:
    """ISBA/25/C/WP.1 -> ISBA-25-C-WP.1, usable as a folder name."""
    return re.sub(r"[^A-Za-z0-9.]+", "-", code or "").strip("-")


def first_match(rules, text: str):
    lowered = (text or "").lower()
    for pattern, value in rules:
        if re.search(pattern, lowered):
            return value
    return None


def canonical_submitters(connection: sqlite3.Connection) -> dict:
    """
    ISA's 46 official submitter names, from their `dr_submitter` taxonomy.

    The model returns whatever the document says, so the same body arrives as
    "Académie Africaine", "academie africaine" and "ADVISORY COMMITTEE ON
    PROTECTION". Left alone that produced 342 submitter folders, many of them
    case variants of each other.
    """
    official = {}
    for (name,) in connection.execute(
            "SELECT name FROM cms_terms WHERE taxonomy = 'dr_submitter'"):
        if name:
            official[re.sub(r"[^a-z0-9]", "", name.lower())] = name
    return official


# Verified by hand against actual submitter strings in the corpus, not guessed
# from name similarity alone - substring matching alone is not safe here.
# "Japan" and "Japan Oil, Gas and Metals National Corporation" share a
# prefix but are different submitters: a country and a state-owned company
# that holds its own exploration contract. Same for "UK" against "UK Seabed
# Resources Ltd", a contractor. Both stay separate. Only pairs confirmed to be
# the SAME real-world submitter are merged - e.g. "DOD (later MOES) India" is
# the historical name of the same Indian government department also appearing
# as "Government of India" and "Ministry of Earth Sciences".
SUBMITTER_ALIASES = {
    "africangroupof47memberstates": "African Group",
    "theafricangroup": "African Group",
    "bgr": "BGR", "bgrpms": "BGR",
    "unitedstatesofamerica": "USA", "usa": "USA",
    "unitedstates": "USA", "theunitedstates": "USA",
    "woda": "WODA",
    "kingdomofspain": "Spain",
    "republicofnauru": "Nauru",
    "federativerepublicofbrazil": "Brazil",
    "delegationoftheargentinerepublic": "Argentina",
    # NORI variants, EXACT match only (never prefix). Several real submitter
    # strings are JOINT submissions that happen to start with this company's
    # name - "Nauru Ocean Resources Inc., Tonga Offshore Mining Ltd. and Blue
    # Minerals Jamaica Ltd." names three separate contractors, and a prefix
    # rule would wrongly fold that joint filing into NORI alone.
    "nori": "NORI",
    "nauruoceanresourcesincnori": "NORI",
    "nauruoceanresourceincnori": "NORI",       # "Resource" (no s), a typo in the source
    "nauruoceanresourcesinc": "NORI",
    "governmentofindia": "India", "dodlatermoesindia": "India",
    "govtofindia": "India",
    "uk": "United Kingdom", "unitedkingdom": "United Kingdom",
    "governmentorinstitution": "Government or Institution",
    "governmentinstitution": "Government or Institution",
    "jogmec": "JOGMEC",
}

# Checked by PREFIX rather than exact match, because these carry a variable
# suffix in real submitter text: "BGR Hannover, Germany",
# "Friends of the President (United Kingdom)", "Friends of the President
# Group on Protection of Submarine Cables and Pipelines". An exact-match
# dict cannot catch a suffix that varies per document.
#
# Deliberately NOT used for country names - "UK, Norway and USA" is a joint
# submission by three parties, and a prefix rule would wrongly fold it into
# whichever country's name it happened to start with.
SUBMITTER_PREFIX_ALIASES = [
    ("germanfederalinstituteforgeosciencesandnaturalresourcesbgr", "BGR"),
    ("federalinstituteforgeosciencesandnaturalresourcesbgr", "BGR"),
    ("bgrhannover", "BGR"),
    ("friendsofthepresident", "Friends of the President"),
    ("japanoilgasandmetalsnational", "JOGMEC"),
    ("worldorganizationofdredgingassociations", "WODA"),
]


def resolve_submitter(raw: str | None, official: dict) -> str:
    if not raw:
        return "Unattributed"
    flat = re.sub(r"[^a-z0-9]", "", raw.lower())
    if flat in SUBMITTER_ALIASES:
        return SUBMITTER_ALIASES[flat]
    for prefix, name in SUBMITTER_PREFIX_ALIASES:
        if flat.startswith(prefix):
            return name
    if flat in official:
        return official[flat]
    # Substring match either way catches "Germany" against "Federal Republic of
    # Germany", and the reverse.
    #
    # But the SHORT-into-LONG direction (flat in key) is unsafe when the
    # official entry is a company, not a state. "Nauru" wrongly matched
    # "Nauru Ocean Resources Inc." this way and misfiled the Republic of
    # Nauru's own submissions under its sponsored contractor's folder - the
    # country name genuinely IS the company's first word, so no length
    # threshold can tell them apart. ISA's dr_submitter taxonomy mixes state
    # and company names in one flat list; this is the only place that
    # distinction can be drawn. A company name is recognised by its legal
    # suffix, checked against the ORIGINAL name since flattening strips the
    # punctuation that would otherwise mark it (", Inc.").
    company_suffix = re.compile(
        r"\b(Inc|Ltd|Co|Corp|Corporation|GmbH|LLC|Pte|PLC|S\.?A\.?)\.?\s*$",
        re.IGNORECASE)
    for key, name in official.items():
        if len(key) <= 5:
            continue
        if key in flat:
            return name
        if flat in key and not company_suffix.search(name):
            return name
    # Title-case so casing alone never splits a folder in two.
    return " ".join(w.capitalize() for w in re.split(r"\s+", raw.strip()))[:40]


def load(connection: sqlite3.Connection):
    site = {}
    for code, organ, session, url in connection.execute(
            "SELECT code, organ, session, file_url FROM session_page_documents"):
        site[url_key(url)] = (code, organ, session)

    # Where each session document lives, so a comment can be filed beside it.
    home_of_code = {}
    for code, organ, session in {v for v in site.values()}:
        if code and session and organ:
            top = organ.split("/")[0]
            folder = ORGAN_FOLDER.get(top, top)
            home_of_code.setdefault(
                code.upper(), f"Sessions/Session-{session}/{folder}")

    has_st_code = "st_code" in {r[1] for r in connection.execute(
        "PRAGMA table_info(classified)")}

    rows = connection.execute(f"""
        SELECT c.row_key, d.sha256, d.url, c.title, c.canonical_code, c.session,
               cc.kind, cc.origin, cc.subject, cc.responds_to, cc.relationship,
               cc.submitter, c.language, {"c.st_code" if has_st_code else "NULL"}
        FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN content_classification cc ON cc.sha256 = d.sha256
        WHERE c.folder != '_Excluded'
    """).fetchall()
    return site, home_of_code, rows


def duplicate_map(connection: sqlite3.Connection) -> dict:
    """sha256 -> canonical sha256, from the content-overlap dedup pass."""
    try:
        return dict(connection.execute(
            "SELECT sha256, canonical_sha256 FROM content_duplicate"))
    except sqlite3.OperationalError:
        return {}


def identity_groups(rows, dup_of: dict) -> dict:
    """
    Cluster rows that are the SAME DOCUMENT so they get one folder decision
    instead of racing to different ones.

    Luca caught this directly: ISBA/1/A/1 through /A/6 each had two uploads -
    an original harvest and a 2024 re-harvest under a different URL, BYTE
    IDENTICAL (same sha256) but two separate `classified` rows. Only the
    re-harvest's URL matched ISA's live session page, so the pipeline proposed
    Assembly for one row and General for the other - the same document in two
    folders. He also caught a harder case a hash cannot see: four rows titled
    "Environmental DNA Studies..." with three DIFFERENT sha256 values, 96.6%
    identical by word overlap once actually checked - a re-exported PDF, not
    unrelated files. "This probably happens for many other cases... throughout
    the corpus" - checked, not assumed: 1,133 further files matched this way.

    The grouping key is, in order: (code or ST code, language) when a code
    exists - the strongest identity signal - else the row's content identity
    after mapping through the duplicate table, which folds in both the exact
    byte match (same sha256 needs no mapping) and the verified content match.
    """
    # Byte-identical rows are unified FIRST, before the code/language split -
    # but only when doing so cannot discard a genuinely distinct identity. 32
    # blobs still split after the first fix because one duplicate copy had a
    # code and its byte-identical sibling did not (an unrelated parsing miss),
    # and keying on "code present or not" put them in different buckets.
    #
    # A single blob CAN legitimately carry two different real codes - a joint
    # Assembly/Council report is filed under both, correctly, in two folders
    # (158 of the 192 remaining split blobs are exactly this). Merging those
    # into one would be a regression, not a fix. So: merge an uncoded
    # duplicate into ITS sibling's code only when the blob has at most ONE
    # distinct real code; where two or more real codes share a blob, each
    # keeps its own code+language key as before.
    by_sha: dict[str, list] = defaultdict(list)
    for row in rows:
        by_sha[dup_of.get(row[1], row[1])].append(row)

    groups: dict[tuple, list] = defaultdict(list)
    for canonical_sha, members in by_sha.items():
        distinct_codes = {r[4] for r in members if r[4]}

        if len(distinct_codes) <= 1:
            code = next(iter(distinct_codes), None)
            st_code = next((r[13] for r in members if r[13]), None)
            language = next((r[12] for r in members if r[12]), None)
            if code:
                key = ("code", code.upper(), language)
            elif st_code:
                key = ("code", st_code.upper(), language)
            else:
                key = ("content", canonical_sha)
            groups[key].extend(members)
        else:
            # Two or more real codes on one blob: a joint document. Preserve
            # the per-code split rather than collapsing it.
            for row in members:
                code, st_code, language = row[4], row[13], row[12]
                if code:
                    key = ("code", code.upper(), language)
                elif st_code:
                    key = ("code", st_code.upper(), language)
                else:
                    key = ("content", canonical_sha)
                groups[key].append(row)
    return groups


def decide(row, site, home_of_code, commented_codes=frozenset(), official=None):
    """Returns (folder, why)."""
    (row_key, sha, url, title, code, session,
     kind, origin, subject, responds_to, relationship, submitter,
     language, st_code) = row

    # 0. Internal document codes ISA names but never session-numbers.
    #
    # ISBA/ST/SGB, ISBA/ST/AI and ISBA/ST/IC are the three series on ISA's own
    # internal-documents page, each YEAR + NUMBER rather than session-scoped.
    # classify.py's code parser requires a session number right after "ISBA"
    # and never matched these - 287 documents carried a real code that stayed
    # invisible until scripts/recognize_st_codes.py found it directly in the
    # text. Grouped by series and year to mirror ISA's own page.
    if st_code:
        match = re.match(r"ISBA/ST/(SGB|AI|IC)/(\d{4})/", st_code.upper())
        if match:
            series, year = match.groups()
            name = {"SGB": "Secretary-Generals-Bulletins",
                    "AI": "Administrative-Instructions",
                    "IC": "Information-Circulars"}[series]
            return (f"Internal-and-Administrative/{name}/{year}", "st-code")

    # 1. ISA says so.
    hit = site.get(url_key(url))
    if hit:
        site_code, organ, site_session = hit
        top = (organ or "").split("/")[0]
        if top == "Statements":
            inner = (organ.split("/", 1)[1] if "/" in organ else "")
            folder = f"Sessions/Session-{site_session}/Statements"
            if inner:
                folder += f"/{slug(inner)}"
            return folder, "session-page"
        folder = f"Sessions/Session-{site_session}/{ORGAN_FOLDER.get(top, top)}"
        # A document only earns its own folder if comments will sit beside it.
        # Giving every coded document one produced 1,904 folders under Sessions,
        # most holding a single document and nothing else - a directory to click
        # through for no gain.
        if site_code and site_code.upper() in commented_codes:
            folder += f"/{code_slug(site_code)}"
        return folder, "session-page"

    # 2. A genuine relationship files a document beside the one it discusses.
    #    mentions_only and supersedes are deliberately excluded: a passing
    #    citation is not aboutness.
    if (relationship in ("comments_on", "proposes_amendment_to", "responds_to")
            and responds_to):
        parent = home_of_code.get(responds_to.upper())
        if parent:
            return (f"{parent}/{code_slug(responds_to)}/Comments", "relationship")

        # The parent is not on a session page - typically a CRP, which the
        # session tabs do not list. The session is in the code itself, so the
        # comment can still be filed with its parent rather than dumped.
        session_match = re.match(r"ISBA/(\d+)/([A-Z]+)", responds_to.upper())
        if session_match:
            number, body = session_match.groups()
            organ = {"A": "Assembly", "C": "Council", "FC": "Finance-Committee",
                     "LTC": "Legal-and-Technical-Commission"}.get(body, "General")
            return (f"Sessions/Session-{number}/{organ}/"
                    f"{code_slug(responds_to)}/Comments", "relationship-by-code")

        # "DR 48bis", "DR46bis" - a draft regulation, not an ISBA document.
        dr_match = re.match(r"\s*DR\s*[- ]?(\d+\s*\w*)", responds_to, re.I)
        if dr_match:
            number = re.sub(r"\s+", "", dr_match.group(1))
            return (f"Mining-Code/Draft-Exploitation-Regulations/"
                    f"Regulation-{number}/Comments", "relationship-draft-reg")

        return (f"Mining-Code/Draft-Exploitation-Regulations/"
                f"{code_slug(responds_to)}/Comments", "relationship-orphan")

    # 2b. A document that HAS comments must sit with them.
    #
    # Without this, ISBA/25/C/WP.1 itself was routed by subject to
    # Mining-Code/Draft-Exploitation-Regulations while its comments sat in
    # Sessions/Session-25/Council/ISBA-25-C-WP.1/Comments - the parent separated
    # from its own commentary, which is precisely the arrangement Luca asked for
    # and the opposite of what he wanted. It happens whenever a session page did
    # not match the file's URL, so the document never went through branch 1.
    if code and code.upper() in commented_codes:
        parent = home_of_code.get(code.upper())
        if parent:
            return f"{parent}/{code_slug(code)}", "own-comments"
        found = re.match(r"ISBA/(\d+)/([A-Z]+)", code.upper())
        if found:
            number, body = found.groups()
            organ = {"A": "Assembly", "C": "Council", "FC": "Finance-Committee",
                     "LTC": "Legal-and-Technical-Commission"}.get(body, "General")
            return (f"Sessions/Session-{number}/{organ}/{code_slug(code)}",
                    "own-comments-by-code")

    # 2c. Any well-formed session code goes to Sessions, full stop.
    #
    # Luca, more than once: "anything with a code should be in sessions."
    # Checked directly: 238 of 12,949 session-coded documents were NOT in
    # Sessions/ - ISBA/8/LTC/2/Corr.1 (Chinese) landed in Mining-Code by
    # subject match instead. The gap was that Sessions/ was only reached via
    # branch 1 (an exact URL match on a live session page) or the
    # official-by-session fallback, which is gated on the AI classifier's
    # `kind` field - the same field already known to be unreliable (the
    # Technical Studies catch-all problem). A document's OWN code is stronger
    # evidence than what the classifier guessed it was FOR. This branch does
    # not need commented_codes or home_of_code - 2b already handled a document
    # that has its own comments; this is everything else with a real code.
    if code:
        found = re.match(r"^ISBA/(\d+)/(A|C|LTC|FC)/", code.upper())
        if found:
            number, body = found.groups()
            organ = {"A": "Assembly", "C": "Council", "FC": "Finance-Committee",
                     "LTC": "Legal-and-Technical-Commission"}[body]
            return f"Sessions/Session-{number}/{organ}", "coded-to-sessions"

    # 3. What the document is about.
    folder = first_match(SUBJECT_RULES, f"{subject or ''} {title or ''}")
    if folder:
        if folder.endswith("/REMPs"):
            region = first_match(REGIONS, f"{subject or ''} {title or ''}")
            folder += f"/{region or 'General'}"
        elif folder == "Exploration-Contracts":
            mineral = first_match(MINERALS, f"{subject or ''} {title or ''}")
            folder += f"/{mineral or 'General'}"
        elif folder == "Workshops":
            # ISA organises workshops BY YEAR - their workshop_year taxonomy has
            # 17 terms. Slugging the subject instead gave 212 folders, one per
            # document.
            year = re.search(r"(19|20)\d{2}", f"{subject or ''} {title or ''}")
            if year:
                folder += f"/{year.group(0)}"
        # An external document on an internal subject is still someone's
        # submission; keep the split Luca asked for.
        #
        # Trusts origin + a known submitter, not kind. A genuine African Group
        # comment on draft standards and guidelines landed in
        # Mining-Code/Standards-and-Guidelines instead of the Group's own
        # folder because content_classification gave it kind=technical_study -
        # the same catch-all unreliability already found for the numbered
        # Technical Studies. origin=external and a real submitter name is
        # stronger, independently-checked evidence for WHOSE submission this
        # is than a kind label already known to be a dumping ground.
        if origin == "external" and submitter:
            who = slug(resolve_submitter(submitter, official or {}), 40)
            return f"Member-and-Stakeholder-Submissions/{who}/{folder}", "subject+submitter"
        return folder, "subject"

    # 4a. An official ISA document that no session page listed. Subjects like
    #     "Agenda for the 30th session" and "Indicative Programme of Work for the
    #     30th Session" are plainly session material; they simply were not in a
    #     tab. The session number goes to Luca's per-session General folder.
    #     Without this, 2,812 official documents fell through to Unsorted.
    if kind == "official_document":
        number = session
        if not number:
            found = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+session",
                              f"{subject or ''} {title or ''}", re.I)
            if found:
                number = int(found.group(1))
        if not number and code:
            found = re.match(r"ISBA/(\d+)/", code.upper())
            if found:
                number = int(found.group(1))
        if number:
            return f"Sessions/Session-{number}/General", "official-by-session"
        return "Legal-and-Governing-Texts/Undated-Official-Documents", "official-undated"

    # 4b. Technical studies are held back deliberately. The kind is a catch-all -
    #     1,715 of 2,966 came back external, and ISA-Technical-Study-32 among
    #     them - so they are matched by title against ISA's numbered series in a
    #     separate pass rather than trusted here.
    if kind == "technical_study":
        return ("Technical-Studies-and-Publications/Pending-Title-Match",
                "technical-study-deferred")

    # 4. What kind of thing it is.
    if kind in KIND_FALLBACK:
        folder = KIND_FALLBACK[kind]
        if kind in ("member_state_submission", "stakeholder_comment"):
            folder += f"/{slug(resolve_submitter(submitter, official or {}), 40)}"
        elif kind == "statement_or_speech" and submitter:
            folder += f"/{slug(resolve_submitter(submitter, official or {}), 40)}"
        return folder, "kind"

    return "Unsorted", "none"


MIN_FOLDER = 3


def consolidate(proposals: list[tuple], minimum: int = MIN_FOLDER) -> list[tuple]:
    """
    Collapse a folder holding fewer than `minimum` documents into its parent.

    Luca: "ensure that all documents are in folders but do not over perscribe."
    A folder holding one document is a directory to click through for no gain,
    and 679 of them were being produced. Repeated until stable, because merging
    one level can leave the parent still too small.

    Top-level folders are never collapsed - there is nowhere above them to go.
    """
    for _ in range(6):
        counts = Counter(folder for _, folder, _ in proposals)
        small = {f for f, n in counts.items() if n < minimum and "/" in f}
        if not small:
            break
        proposals = [
            (key, folder.rsplit("/", 1)[0] if folder in small else folder, why)
            for key, folder, why in proposals
        ]
    return proposals


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--tree", action="store_true")
    parser.add_argument("--sample")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(str(DB), timeout=30)
    site, home_of_code, rows = load(connection)
    official = canonical_submitters(connection)
    dup_of = duplicate_map(connection)

    # Pre-pass: which documents actually have comments filed against them. Only
    # those need a folder of their own; the rest sit directly in their organ.
    commented_codes = {
        (row[9] or "").upper() for row in rows
        if row[10] in ("comments_on", "proposes_amendment_to", "responds_to")
        and row[9]
    }

    # Decide ONCE per identity group, then apply that decision to every row in
    # it. Deciding per ROW is what put ISBA/1/A/1 in two folders: its two
    # byte-identical uploads have different URLs, so only one matched ISA's
    # session page and each row reached a different branch of decide().
    groups = identity_groups(rows, dup_of)
    proposals = []
    for key, members in groups.items():
        # The representative is whichever row carries the strongest evidence -
        # a session-page match if any member has one, otherwise the first.
        representative = next(
            (r for r in members if url_key(r[2]) in site), members[0])
        folder, why = decide(representative, site, home_of_code,
                             commented_codes, official)
        for row in members:
            proposals.append((row[0], folder, why))

    proposals = consolidate(proposals)

    if args.apply:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS folder_proposal (
                row_key INTEGER PRIMARY KEY, folder TEXT, why TEXT)""")
        connection.executemany(
            "INSERT OR REPLACE INTO folder_proposal (row_key, folder, why) "
            "VALUES (?,?,?)", proposals)
        connection.commit()
        print(f"wrote {len(proposals):,} proposals to folder_proposal")
        print("nothing moved yet - review, then copy into classified.folder")
        connection.close()
        return

    if args.sample:
        by_key = {r[0]: r for r in rows}
        shown = 0
        for row_key, folder, why in proposals:
            if not folder.startswith(args.sample):
                continue
            row = by_key[row_key]
            print(f"  {folder}")
            print(f"     {(row[3] or '')[:56]:58} [{why}]")
            shown += 1
            if shown >= 30:
                break
        connection.close()
        return

    counts = Counter(f for _, f, _ in proposals)
    tops = Counter(f.split("/")[0] for _, f, _ in proposals)
    whys = Counter(w for _, _, w in proposals)

    print(f"{len(proposals):,} documents\n")
    print("TOP LEVEL")
    for folder, n in tops.most_common():
        print(f"  {folder:44} {n:>7,}")
    print("\nEVIDENCE USED")
    for why, n in whys.most_common():
        print(f"  {why:44} {n:>7,}")
    print(f"\ndistinct folders: {len(counts):,}")
    print(f"max depth       : {max(f.count('/') for f in counts) + 1}")

    if args.tree:
        print("\nSECOND LEVEL")
        second = Counter("/".join(f.split("/")[:2])
                         for _, f, _ in proposals if "/" in f)
        for folder, n in second.most_common(45):
            print(f"  {folder:60} {n:>6,}")

    connection.close()


if __name__ == "__main__":
    main()
