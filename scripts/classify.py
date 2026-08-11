"""
Classify every document: assign a code, language, folder and display label.

All rules live in CONFIG at the top of this file so they can be amended without
touching the logic below. After each run the script prints per-folder counts for
review — nothing is uploaded until those counts look right.

Identity is established in priority order:

  1. WordPress catalogue  - canonical code and human title (most reliable)
  2. Filename parsing     - ISBA code embedded in the filename
  3. Family rules         - recognised filename patterns (DR submissions, etc.)
  4. Other/               - logged with a suggested classification for review

Usage:
    python scripts/classify.py                # classify and report
    python scripts/classify.py --folder Other # inspect one folder
    python scripts/classify.py --sample 30    # show sample classifications
"""

from __future__ import annotations

import argparse
import html
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "metadata.sqlite"

# The separator between code and title. U+2013 EN DASH — not a hyphen, not an
# em dash. Asserted by the Worker health check and by test_label_separator().
LABEL_SEPARATOR = "–"


# ===========================================================================
# CONFIG — edit this block to change classification behaviour
# ===========================================================================

CONFIG = {
    # ISBA body code -> folder name within a session
    "bodies": {
        "A": "Assembly",
        "C": "Council",
        "LTC": "LTC",
        "FC": "Finance-Committee",
        "F": "Finance-Committee",
    },

    # Language letter/suffix -> ISO-ish code stored in metadata.
    # ISA uses -ch for Chinese (confirmed), but -zh appears occasionally.
    "languages": {
        "a": "ar", "ar": "ar", "arabic": "ar",
        "c": "ch", "ch": "ch", "zh": "ch", "chinese": "ch",
        "e": "en", "en": "en", "english": "en",
        "f": "fr", "fr": "fr", "french": "fr",
        "r": "ru", "ru": "ru", "russian": "ru",
        "s": "es", "es": "es", "spanish": "es",
    },

    # Filename families for documents with no ISBA code, in priority order.
    # First match wins, so put specific patterns before general ones.
    # -----------------------------------------------------------------------
    # FOLDER CONSOLIDATION
    #
    # Granular family folders are collapsed into a small top-level set. Detail
    # is not lost — it moves into collections and metadata, which is where
    # people actually search from. A deep folder tree makes browsing worse,
    # not better.
    # -----------------------------------------------------------------------
    "consolidate": {
        "Secretariat/SGB": "Secretariat",
        "Secretariat/AI": "Secretariat",
        "LTC/Working-Papers": "Working-Documents",
        "LTC": "Working-Documents",
        "Unsessioned-ISBA/Assembly": "Session-Documents-Undated",
        "Unsessioned-ISBA/Council": "Session-Documents-Undated",
        "Unsessioned-ISBA/LTC": "Session-Documents-Undated",
        "Unsessioned-ISBA/Finance-Committee": "Session-Documents-Undated",
        "Stakeholder-Submissions/NGOs": "Stakeholder-Submissions",
        "Stakeholder-Submissions/Contractors": "Contractors",
        "Contractors/Public-Information": "Contractors",
        "Contractors/Annual-Reports": "Contractors",
        "Session-Support/Side-Events": "Session-Support",
        "Session-Support/Briefing-Notes": "Session-Support",
        "Session-Support/Agendas": "Session-Support",
        "Session-Support/Lists": "Session-Support",
        "Session-Support/Indicative-Plans-of-Work": "Session-Support",
        "Administration/Terms-of-Reference": "Administration",
        "Administration/Orders": "Administration",
        "Administration/Staff": "Administration",
        "Working-Documents/Facilitator-Texts": "Working-Documents",
        "Working-Documents/Templates": "Working-Documents",
        "Working-Documents/Compilations": "Working-Documents",
        "Working-Documents/Joint-Proposals": "Working-Documents",
        "Publications/Technical-Studies": "Publications",
        "Legacy-Series/SD": "Legacy-Series",
        "Legacy-Series/SB": "Legacy-Series",
        "Draft-Regulations/Submissions": "Draft-Regulations",
        "Comments-and-Reviews": "Draft-Regulations",
        "Environmental-Documents": "Environmental",
        "REMPs": "Environmental",
        "Annexes": "Working-Documents",
        "Journals": "Session-Support",
        "Notes-Verbales": "Correspondence",
        "Nomination-Forms": "Administration",
        "Calls-for-Proposals": "Administration",
        "Rules-of-Procedure": "Governing-Texts",
        "Mining-Code": "Governing-Texts",
        "Capacity-Building": "Capacity-Building-and-Outreach",
        "Outreach-and-Events": "Capacity-Building-and-Outreach",
        "Information-Notes": "Session-Support",
        "Intersessional-Work": "Working-Documents",
        "Reports": "Reports",
        "Statements-and-Interventions": "Statements-and-Interventions",
        "Brochures": "Publications",
        "Briefing-Papers": "Publications",
        "Maps": "Maps",
        "Stakeholder-Responses": "Stakeholder-Submissions",
    },

    "families": [
        # --- LTC working papers: ltc-wp1rev1-en. These carry no session in the
        # filename, so they cannot route to Session-N/LTC and get their own home.
        ("LTC/Working-Papers",           r"^ltc[-_]wp\d"),
        ("LTC",                          r"^ltc[-_]"),

        # --- Sessionless ISBA codes: isba-a-6, ISBA_C_11. Body is known but
        # the session is not; Step 5 recovers it from the document text.
        ("Unsessioned-ISBA/Assembly",    r"^isba[-_]a[-_]\d"),
        ("Unsessioned-ISBA/Council",     r"^isba[-_]c[-_]\d"),
        ("Unsessioned-ISBA/LTC",         r"^isba[-_]ltc[-_]\d"),
        ("Unsessioned-ISBA/Finance-Committee", r"^isba[-_]f[c]?[-_]\d"),

        # Separators vary: "ISBA-ST-SGB-2020-1", "ISBA_ST_AI_2020_4", "ISBA ST SGB 2020 1"
        ("Secretariat/SGB",              r"^isba[-_ ]st[-_ ]sgb"),
        ("Secretariat/AI",               r"^isba[-_ ]st[-_ ]ai"),
        ("Secretariat",                  r"^isba[-_ ]st[-_ ]"),

        # DR submissions appear as "Japan_DR47", "DR.44Intersessional", "DR 91_GER"
        ("Draft-Regulations/Submissions", r"[-_ .]DR[-_ .]?\d+|^DR[-_ .]?\d+"),

        # Indicative Plan of Work — session planning documents
        ("Session-Support/Indicative-Plans-of-Work", r"^ipw[-_ ]|^ipw$"),
        ("Journals",                     r"journal"),
        ("Nomination-Forms",             r"nom[-_]?form|nomination|^nom[-_.]?\d*$"),
        ("Workshops-and-Training",       r"workshop|training|webinar"),
        ("Calls-for-Proposals",          r"^cfp[-_]"),
        ("Notes-Verbales",               r"^nv[-_.]|note[-_ ]verbale"),
        ("Rules-of-Procedure",           r"^rop[-_]"),
        ("Publications/Technical-Studies", r"^(ts|tstudy|techstudy)\d|technical[-_ ]study"),
        ("Statements-and-Interventions", r"statement|intervention|declaration|remarks"),
        ("Annexes",                      r"annex"),
        ("Legacy-Series/SD",             r"^sd-?\d"),
        ("Legacy-Series/SB",             r"^sb[-_]\d"),

        # --- Observer and stakeholder organisations. These submit comments on
        # draft regulations and standards, and are named by organisation.
        ("Stakeholder-Submissions/NGOs",
         r"^(pew|dosi|iucn|wwf|dscc|greenpeace|oceancare|"
         r"the[-_ ]ocean[-_ ]foundation|ocean[-_ ]conservancy|blue[-_ ]climate)"),
        ("Stakeholder-Submissions/Contractors",
         r"^(nori|gsr|ukssr|uk[-_ ]seabed|bgr|ifremer|comra|deepgreen|"
         r"tometal|marawa|nauru[-_ ]ocean|tonga[-_ ]offshore|cminerals)"),

        # --- Member State submissions. Kept after NGO/contractor rules so
        # "Nauru Ocean Resources Inc" routes to contractors, not to Nauru.
        ("Member-State-Submissions",     r"^(nauru|italy|norway|spain|germany|ger|uk|"
                                         r"tonga|chile|china|mexico|belgium|france|japan|"
                                         r"portugal|poland|india|brazil|canada|australia|"
                                         r"netherlands|switzerland|costa[-_ ]?rica|"
                                         r"russian[-_ ]federation|russia|usa|united[-_ ]states|"
                                         r"jamaica|singapore|korea|indonesia|argentina|"
                                         r"ireland|finland|denmark|sweden|austria|"
                                         r"micronesia|fsm|kiribati|cook[-_ ]islands|"
                                         r"vanuatu|fiji|palau|bangladesh|egypt|"
                                         r"south[-_ ]africa|kenya|nigeria|ghana|cameroon)"
                                         # Allow a bare country name with nothing after it:
                                         # files are literally called "Norway", "italy".
                                         r"([-_ .]|$)"),

        # --- Meeting and session support material.
        ("Session-Support/Side-Events",  r"^side[-_ ]event|side[-_ ]events"),
        ("Session-Support/Briefing-Notes", r"^briefing[-_ ]note|briefing[-_ ]paper"),
        ("Session-Support/Agendas",      r"^agenda|provisional[-_ ]agenda"),
        ("Session-Support/Lists",        r"^list[-_ ]|^list-\d|list[-_ ]of[-_ ]participants"),

        # --- Comments and reviews on draft instruments.
        ("Comments-and-Reviews",         r"^comments?[-_ .]|^review[-_ ]of|^review[-_ ]template"),

        # --- Regulation-specific proposals: Reg_10_Russia
        ("Draft-Regulations/Submissions", r"^reg[-_]\d+[-_]"),

        # --- Capacity building and outreach.
        ("Capacity-Building",            r"capacity[-_ ]building|internship|scholarship|"
                                         r"training[-_ ]programme|women[-_ ]in[-_ ]"),
        ("Outreach-and-Events",          r"^isa[-_ ]\d+th|anniversary|^call[-_ ]for[-_ ]"),

        # --- Administrative and governance material -------------------------
        ("Administration/Terms-of-Reference", r"^tor[-_ ]|terms[-_ ]of[-_ ]reference"),
        ("Administration/Orders",        r"^order[-_ ]no|^order[-_ ]\d"),
        ("Administration/Staff",         r"staff[-_ ]rule|staff[-_ ]regulation|"
                                         r"^isa[-_ ]?staff|financial[-_ ]regulation"),
        ("Administration",               r"^isa[-_ ](rules|regs|policy|procedure)"),

        # --- Intersessional and working-group material ----------------------
        ("Intersessional-Work",          r"^intersessional|intersessional[-_ ](work|outcome|group)|"
                                         r"^iwg[-_ ]|open[-_ ]ended[-_ ]working|^oewg"),
        ("Working-Documents/Facilitator-Texts",
                                         r"facilitator|^env[-_ ]facilitat|revised[-_ ]text|"
                                         r"consolidated[-_ ]text|president.?s[-_ ]text"),
        ("Working-Documents/Templates",  r"^template[-_ ]|_template|proposal[-_ ]template"),
        ("Working-Documents/Compilations", r"^compilation[-_ ]|compilation[-_ ]of"),
        ("Working-Documents/Joint-Proposals", r"^joint[-_ ](proposal|submission|text)"),

        # --- REMP material not already collected ----------------------------
        ("REMPs",                        r"^remp[-_ ]|[-_ ]remp[-_ ]|regional[-_ ]environmental[-_ ]management"),

        # --- Contract and contractor information ----------------------------
        ("Contractors/Public-Information", r"^public[-_ ]info|public[-_ ]information[-_ ]on[-_ ]contract"),
        ("Contractors/Annual-Reports",   r"^annual[-_ ]report|contractor[-_ ]report"),

        # --- Environmental documents ----------------------------------------
        ("Environmental-Documents",      r"^env[-_ ]|environmental[-_ ](impact|assessment|management)|"
                                         r"^eia[-_ ]|^eis[-_ ]"),

        # --- Reports (generic, last resort before Other) --------------------
        ("Reports",                      r"^report[-_ ]|[-_ ]report[-_ ]|^outcomes?[-_ ]report"),
        ("Information-Notes",            r"^information[-_ ]|^info[-_ ]note|information[-_ ]note"),
    ],

    # Session-scoped series that carry a session number but no body.
    # sb- = "seabed" (English), fm- = "fonds marins" (French) — same series.
    # Separators vary: sb-20-3, sb_10_10, fm-16-20
    "session_series": [
        (r"^sb[-_]?(\d{1,2})[-_]", "en"),
        (r"^fm[-_]?(\d{1,2})[-_]", "fr"),
    ],

    # Anything matching these is excluded from the corpus entirely.
    "exclusions": [
        (4647, "WordPress database export containing personal data"),
    ],
    "exclusion_patterns": [
        (r"wordpress.*\.xml", "WordPress export file"),
    ],

    # -----------------------------------------------------------------------
    # COLLECTIONS — how colleagues actually look for documents.
    #
    # A folder is where a file lives (exactly one). A collection is a way of
    # finding it (any number). The same document can sit in Session-27/Council/
    # while appearing under both "Mining Code" and "Technical Studies".
    #
    # These mirror the isa.org.jm navigation, because that is the structure
    # colleagues already know.
    # -----------------------------------------------------------------------
    "collections_from_post_type": {
        "documents":            "Session Documents",
        "workshops":            "Workshops",
        "publications":         "Publications",
        "mining_code":          "Mining Code",
        "maps":                 "Maps",
        "contractor":           "Contractors",
        "briefing_papers":      "Briefing Papers",
        "brochures":            "Brochures",
        "statements_speeches":  "Statements and Speeches",
        "isa_dr_document":      "Draft Exploitation Regulations",
        "stakeholder_response": "Stakeholder Responses",
    },

    # Collections detected from the title, for material the catalogue misses.
    "collections_from_title": [
        ("Technical Studies",  r"^(ts|tstudy|techstudy)\d|technical[-_ ]study"),
        # Submissions on the draft exploitation regulations are named
        # {Country}_DR{n} and never appear under the isa_dr_document post type,
        # so the collection must be inferred from the filename.
        ("Draft Exploitation Regulations",
         r"[-_ ]DR[-_ ]?\d+|draft[-_ ]exploitation[-_ ]regulation"),
        ("REMPs",              r"\bremp\b|regional[-_ ]environmental[-_ ]management[-_ ]plan"),
        ("Mining Code",        r"mining[-_ ]code|regulations[-_ ]on[-_ ](prospecting|exploration|exploitation)"),
        ("Standards and Guidelines", r"standard.{0,20}guideline|guidelines[-_ ]for"),
        ("Recommendations for Guidance", r"recommendation.{0,30}guidance"),
        ("Decisions",          r"\bdecision\b"),
        ("Annual Reports",     r"annual[-_ ]report"),
        ("Strategic Plan",     r"strategic[-_ ]plan|high[-_ ]level[-_ ]action[-_ ]plan"),
        ("Workshops",          r"workshop"),
    ],
}

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# Session and body may be fused (isba-17c-12) or separated (ISBA_31_C_4).
# LTC and FC precede A|C|F so Commission documents are not read as Council.
CODE_PATTERN = re.compile(
    r"ISBA[/\-_]?(\d{1,2})[/\-_]?(LTC|FC|A|C|F)[/\-_]?"
    r"(?:(L|CRP|INF|WP)[./\-_]?)?(\d+)",
    re.IGNORECASE,
)

REVISION_PATTERN = re.compile(r"(Rev|Add|Corr)[./\-_]?(\d+)", re.IGNORECASE)

# Submissions on the draft exploitation regulations. The regulation number is
# the SUBJECT, and everything commenting on it belongs together regardless of
# who submitted it — 95 submissions on DR-2 from Germany, Nauru, Pew and others
# are one conversation, not 95 unrelated files.
DR_THREAD_PATTERN = re.compile(r"[-_ .]?DR[-_ .]?(\d+)\s*(bis|ter|alt)?", re.IGNORECASE)

# Who submitted it — kept as metadata for filtering, not as folder structure.
#
# The name sits on either side of the DR marker depending on how the file was
# named: "Japan_DR47" but also "ME_DR48bis_Pew Charitable Trusts", where the
# leading token is meaningless and the real submitter follows.
SUBMITTER_BEFORE = re.compile(
    r"^(?P<name>[A-Za-z][A-Za-z\-_ ]{2,28}?)[-_ .]*DR[-_ .]?\d+", re.IGNORECASE)
SUBMITTER_AFTER = re.compile(
    r"DR[-_ .]?\d+\s*(?:bis|ter|alt)?[-_ .]+(?P<name>[A-Za-z][A-Za-z\-_ ]{2,40})",
    re.IGNORECASE)

# Tokens that appear beside a DR number but name no one.
NOT_A_SUBMITTER = {
    "dr", "draft", "me", "rev", "final", "clean", "text", "prez", "pres",
    "prestext", "prez text", "pres text", "presentation", "tracked", "updated",
    "comments", "comment", "proposal", "textual", "instit", "env", "ice",
    "iwg", "oewg", "wg", "annex", "add", "part", "item", "session", "new",
    "alt", "bis", "ter", "v1", "v2", "docx", "pdf",
}


def clean_submitter(candidate: str | None) -> str | None:
    """Reject fragments that are format markers rather than names."""
    if not candidate:
        return None
    name = candidate.replace("_", " ").replace("-", " ").strip()
    name = re.sub(r"\s+", " ", name)
    if not name or name.lower() in NOT_A_SUBMITTER:
        return None
    # A name made entirely of noise words is not a name.
    words = [w for w in name.lower().split() if w not in NOT_A_SUBMITTER]
    if not words:
        return None
    if len(name) < 3:
        return None
    return name.title()

# Language is encoded at least six different ways across the corpus.
LANGUAGE_PATTERNS = [
    # "ISBA_27_C_18-2204755S" — UN document number with trailing language letter
    (re.compile(r"\d{6,7}([EFSRAC])$", re.IGNORECASE), "un_symbol", 0.95),
    # "isba24-fc-2-es", "sd24-en"
    (re.compile(r"[-_](en|fr|es|ru|ar|ch|zh)$", re.IGNORECASE), "suffix", 0.95),
    # "ISBA_4_A_8 - CH"
    (re.compile(r"\s[-–]\s(AR|CH|ZH|EN|FR|ES|RU)$", re.IGNORECASE), "spaced", 0.95),
    # "ISBA_30_C_7 ... _ English"
    (re.compile(r"[_\s](english|french|spanish|russian|arabic|chinese)$", re.IGNORECASE),
     "spelled", 0.95),
    # "ISBA_31_LTC_4_F"
    (re.compile(r"_([EFSRAC])$"), "letter_underscore", 0.75),
    # "25c-17-r"
    (re.compile(r"-([efsrac])$"), "letter_hyphen", 0.6),
]

WP_DUPLICATE_SUFFIX = re.compile(r"(_\d+)+$")
EXTENSION_SUFFIX = re.compile(r"\.(pdf|docx?|xlsx?|pptx|txt)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def clean_title(title: str) -> str:
    """Strip WordPress duplicate markers and any trailing file extension."""
    cleaned = EXTENSION_SUFFIX.sub("", (title or "").strip())
    return WP_DUPLICATE_SUFFIX.sub("", cleaned)


def detect_language(title: str) -> tuple[str | None, float, str | None]:
    """
    Work out a document's language from its filename.

    Returns (language, confidence, method). The single-letter forms are
    genuinely ambiguous — "-c" could be Chinese or an unrelated suffix — so
    they carry lower confidence and can be overridden by document content later.
    """
    cleaned = clean_title(title)
    for pattern, method, confidence in LANGUAGE_PATTERNS:
        match = pattern.search(cleaned)
        if match:
            token = match.group(1).lower()
            language = CONFIG["languages"].get(token)
            if language:
                return language, confidence, method
    return None, 0.0, None


def parse_code(text: str) -> dict | None:
    """Extract the first ISBA code from a string."""
    match = CODE_PATTERN.search(text or "")
    if not match:
        return None
    body = match.group(2).upper()
    if body == "F":
        body = "FC"
    return {
        "session": int(match.group(1)),
        "body": body,
        "subtype": (match.group(3) or "").upper(),
        "number": int(match.group(4)),
    }


def format_code(parts: dict, revision: str = "") -> str:
    """Render parsed parts back into canonical form: ISBA/27/C/4."""
    pieces = ["ISBA", str(parts["session"]), parts["body"]]
    if parts["subtype"]:
        pieces.append(f"{parts['subtype']}.{parts['number']}")
    else:
        pieces.append(str(parts["number"]))
    code = "/".join(pieces)
    return f"{code}/{revision}" if revision else code


def folder_for(parts: dict) -> str:
    """
    Session-first hierarchy, nested under a single Sessions/ parent.

    Without the parent, 31 Session-N folders sat at the top level and drowned
    out everything else. Sessions/Session-27/Council/ keeps the hierarchy while
    leaving the top level readable.
    """
    body_folder = CONFIG["bodies"].get(parts["body"], parts["body"])
    return f"Sessions/Session-{parts['session']}/{body_folder}"


def match_family(title: str) -> str | None:
    for folder, pattern in CONFIG["families"]:
        if re.search(pattern, title, re.IGNORECASE):
            return CONFIG["consolidate"].get(folder, folder)
    return None


# Language markers, used to strip variants when grouping files into documents.
_LANG_STRIP = [
    r"[-_ ](en|fr|es|ru|ar|ch|zh)$",
    r"\s*[-–]\s*(ar|ch|zh|en|fr|es|ru)$",
    r"_[EFSRAC]$",
    r"-[efsrac]$",
    r"\d{6,7}[efsrac]$",
]


def document_group(title: str, code: str | None) -> str:
    """
    Collapse a file into the DOCUMENT it belongs to.

    "Composition of the Council" exists as six language versions, several
    WordPress re-uploads and sometimes a revision — 24,458 files reduce to
    11,164 documents. The browser shows one entry per document with its
    variants inside, rather than a dozen near-identical rows.

    Where a canonical code exists it IS the identity: same code means same
    document. Otherwise the filename is stripped of language markers only.

    Trailing numbers are NOT stripped from bare names — PEW_1 and PEW_2 are
    different Pew submissions, not two copies of one document.
    """
    if code:
        return code

    text = EXTENSION_SUFFIX.sub("", (title or "").lower())
    for pattern in _LANG_STRIP:
        stripped = re.sub(pattern, "", text, flags=re.IGNORECASE)
        if stripped != text:
            # A language marker was present, so any trailing _N after it is a
            # WordPress re-upload of the same language version.
            text = WP_DUPLICATE_SUFFIX.sub("", stripped)
            break

    return re.sub(r"[-_\s]+", "-", text).strip("-") or (title or "").lower()


def match_dr_thread(title: str) -> tuple[str, str, str | None] | None:
    """
    Route a draft-regulation submission to its subject thread.

    Returns (folder, thread, submitter). All comments on Draft Regulation 15
    land in Draft-Regulations/DR-15/ whoever wrote them, so the discussion of
    one regulation can be read in one place.
    """
    match = DR_THREAD_PATTERN.search(title)
    if not match:
        return None

    thread = f"DR-{int(match.group(1))}"
    if match.group(2):
        thread += f"-{match.group(2).lower()}"

    # Try both sides of the DR marker and keep whichever yields a real name.
    before = SUBMITTER_BEFORE.match(title)
    after = SUBMITTER_AFTER.search(title)
    candidates = [clean_submitter(m.group("name")) for m in (before, after) if m]
    candidates = [c for c in candidates if c]
    # Prefer the longer candidate: "Pew Charitable Trusts" over a stray prefix.
    submitter = max(candidates, key=len) if candidates else None

    return f"Draft-Regulations/{thread}", thread, submitter


def match_session_series(title: str) -> tuple[str, str] | None:
    """sb-20-3 -> (Session-20/General, en);  fm-20-3 -> (Session-20/General, fr)"""
    for pattern, language in CONFIG["session_series"]:
        match = re.search(pattern, title, re.IGNORECASE)
        if match:
            return f"Sessions/Session-{int(match.group(1))}/General", language
    return None


def is_excluded(wp_id: int | None, title: str) -> str | None:
    for excluded_id, reason in CONFIG["exclusions"]:
        if wp_id == excluded_id:
            return reason
    for pattern, reason in CONFIG["exclusion_patterns"]:
        if re.search(pattern, title or "", re.IGNORECASE):
            return reason
    return None


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_tables(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        DROP TABLE IF EXISTS classified;
        DROP TABLE IF EXISTS document_codes;

        CREATE TABLE classified (
            row_key         INTEGER PRIMARY KEY,
            title           TEXT,
            url             TEXT,
            ext             TEXT,
            bytes           INTEGER,
            canonical_code  TEXT,
            session         INTEGER,
            body            TEXT,
            subtype         TEXT,
            doc_number      INTEGER,
            revision        TEXT,
            language        TEXT,
            language_conf   REAL,
            language_method TEXT,
            folder          TEXT NOT NULL,
            display_label   TEXT NOT NULL,
            human_title     TEXT,
            identity_source TEXT NOT NULL,
            excluded_reason TEXT,
            -- Files sharing a document_group are variants of one document:
            -- language versions, WordPress re-uploads, format alternatives.
            document_group  TEXT,
            -- The subject a document discusses (e.g. DR-15). Submissions from
            -- every country and NGO on one regulation share a thread.
            thread          TEXT,
            -- Who submitted it. Metadata for filtering, not folder structure.
            submitter       TEXT
        );
        CREATE INDEX idx_cls_thread ON classified(thread);
        CREATE INDEX idx_cls_group  ON classified(document_group);
        CREATE INDEX idx_cls_folder ON classified(folder);
        CREATE INDEX idx_cls_code   ON classified(canonical_code);
        CREATE INDEX idx_cls_lang   ON classified(language);

        -- Joint documents carry more than one code. One R2 copy is stored under
        -- the first code's folder; the browser lists it under every code here.
        CREATE TABLE document_codes (
            row_key INTEGER NOT NULL,
            code    TEXT NOT NULL,
            session INTEGER,
            body    TEXT,
            is_primary INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (row_key, code)
        );
        CREATE INDEX idx_doccodes_code ON document_codes(code);

        -- A folder is where a file lives; a collection is a way of finding it.
        -- One document can belong to many collections — this is what makes
        -- "show me the Mining Code" work alongside "show me session 27".
        DROP TABLE IF EXISTS document_collections;
        CREATE TABLE document_collections (
            row_key    INTEGER NOT NULL,
            collection TEXT NOT NULL,
            source     TEXT NOT NULL,   -- 'post_type' or 'title'
            PRIMARY KEY (row_key, collection)
        );
        CREATE INDEX idx_collections ON document_collections(collection);
    """)
    connection.commit()


def load_catalogue_identities(connection: sqlite3.Connection) -> dict:
    """
    Map each file URL to the catalogue entry describing it.

    For the `documents` post type the entry's title IS the canonical code and
    its body text is the human-readable title. Other post types carry a human
    title directly.
    """
    identities = {}
    memberships = defaultdict(set)

    for norm_url, post_type, title, excerpt in connection.execute("""
        SELECT f.normalised_url, p.post_type, p.title, p.excerpt
        FROM cms_files f JOIN cms_posts p ON p.post_id = f.post_id
    """):
        # Record EVERY post type this file appears under. A file linked from
        # both `documents` and `mining_code` belongs to both collections — only
        # its folder has to be singular.
        collection = CONFIG["collections_from_post_type"].get(post_type)
        if collection:
            memberships[norm_url].add(collection)

        title = html.unescape(title or "").strip()
        excerpt = html.unescape(excerpt or "").strip()

        if post_type == "documents":
            # Find every code in the title rather than splitting on a separator.
            # ISA punctuates joint documents inconsistently — "ISBA/12/A/7-
            # ISBA/12/C/9" has no space before the hyphen — so splitting dropped
            # the second code and ISBA/12/C/9 looked absent from the corpus when
            # all six of its language versions were present.
            seen_codes = []
            for match in CODE_PATTERN.finditer(title):
                body = match.group(2).upper()
                parts = {
                    "session": int(match.group(1)),
                    "body": "FC" if body == "F" else body,
                    "subtype": (match.group(3) or "").upper(),
                    "number": int(match.group(4)),
                }
                rendered = format_code(parts)
                if rendered not in seen_codes:
                    seen_codes.append(rendered)
            codes = seen_codes
            human = excerpt
        else:
            codes = []
            human = title

        existing = identities.get(norm_url)
        # Prefer an entry that yields codes over one that does not.
        if existing and existing["codes"] and not codes:
            continue
        identities[norm_url] = {
            "codes": codes, "human_title": human,
            "post_type": post_type, "raw_title": title,
        }
    return identities, memberships


def collections_for(title: str, human_title: str | None) -> set[str]:
    """Collections inferred from the document's own wording."""
    haystack = f"{title} {human_title or ''}"
    return {name for name, pattern in CONFIG["collections_from_title"]
            if re.search(pattern, haystack, re.IGNORECASE)}


# ---------------------------------------------------------------------------

def classify_all(connection: sqlite3.Connection) -> list[dict]:
    identities, memberships = load_catalogue_identities(connection)
    results = []

    rows = connection.execute("""
        SELECT row_key, wp_id, title, url, normalised_url, ext, bytes
        FROM csv_rows WHERE file_exists = 1
    """).fetchall()

    for row_key, wp_id, title, url, norm_url, ext, size in rows:
        cleaned = clean_title(title)
        language, confidence, method = detect_language(title)

        record = {
            "row_key": row_key, "title": title, "url": url, "ext": ext, "bytes": size,
            "canonical_code": None, "session": None, "body": None, "subtype": None,
            "doc_number": None, "revision": None,
            "language": language, "language_conf": confidence, "language_method": method,
            "folder": "Other", "display_label": cleaned, "human_title": None,
            "identity_source": "unclassified", "excluded_reason": None,
            "extra_codes": [], "collections": {},
            "thread": None, "submitter": None, "document_group": None,
        }

        excluded = is_excluded(wp_id, title)
        if excluded:
            record.update(folder="_Excluded", identity_source="excluded",
                          excluded_reason=excluded)
            results.append(record)
            continue

        revision_match = REVISION_PATTERN.search(cleaned)
        revision = (f"{revision_match.group(1).title()}.{revision_match.group(2)}"
                    if revision_match else "")

        identity = identities.get(norm_url)

        # --- 1. Catalogue identity ------------------------------------------
        if identity and identity["codes"]:
            primary = parse_code(identity["codes"][0])
            record.update(
                canonical_code=format_code(primary, revision),
                session=primary["session"], body=primary["body"],
                subtype=primary["subtype"], doc_number=primary["number"],
                revision=revision or None,
                folder=folder_for(primary),
                human_title=identity["human_title"] or None,
                identity_source="catalogue",
                extra_codes=identity["codes"][1:],
            )

        # --- 2. Code parsed from the filename -------------------------------
        elif (parsed := parse_code(cleaned)):
            record.update(
                canonical_code=format_code(parsed, revision),
                session=parsed["session"], body=parsed["body"],
                subtype=parsed["subtype"], doc_number=parsed["number"],
                revision=revision or None,
                folder=folder_for(parsed),
                human_title=(identity or {}).get("human_title") or None,
                identity_source="filename_code",
            )

        # --- 3. Draft-regulation threads ------------------------------------
        # Checked before family rules so a Pew or Germany submission routes by
        # the regulation it comments on, not by who sent it.
        elif (thread_match := match_dr_thread(cleaned)):
            folder, thread, submitter = thread_match
            record.update(folder=folder, identity_source="dr_thread",
                          thread=thread, submitter=submitter)

        # --- 4. Session-scoped series (sb-/fm-) -----------------------------
        elif (series := match_session_series(cleaned)):
            folder, series_language = series
            record.update(folder=folder, identity_source="session_series")
            if not record["language"]:
                record.update(language=series_language, language_conf=0.9,
                              language_method="series")

        # --- 4. Catalogue entry with a human title but no code --------------
        elif identity and identity["human_title"]:
            record.update(
                human_title=identity["human_title"],
                folder={"publications": "Publications",
                        "isa_dr_document": "Draft-Regulations/Submissions",
                        "statements_speeches": "Statements-and-Interventions",
                        "workshops": "Workshops-and-Training",
                        "maps": "Maps", "contractor": "Contractors",
                        "briefing_papers": "Briefing-Papers",
                        "brochures": "Brochures",
                        "mining_code": "Mining-Code",
                        "stakeholder_response": "Stakeholder-Responses",
                        }.get(identity["post_type"], "Publications"),
                identity_source="catalogue_titled",
            )

        # --- 5. Filename family rules ---------------------------------------
        elif (family := match_family(cleaned)):
            record.update(folder=family, identity_source="family_rule")

        # --- Consolidate the folder, then group variants into one document --
        record["folder"] = CONFIG["consolidate"].get(record["folder"], record["folder"])
        record["document_group"] = document_group(cleaned, record["canonical_code"])

        # --- Collections: every route by which this file can be found -------
        record["collections"] = {
            **{c: "post_type" for c in memberships.get(norm_url, set())},
            **{c: "title" for c in collections_for(cleaned, record["human_title"])},
        }
        if record["session"] is not None:
            record["collections"].setdefault("Session Documents", "derived")

        # --- Display label ---------------------------------------------------
        code = record["canonical_code"]
        human = record["human_title"]
        if code and human:
            record["display_label"] = f"{code} {LABEL_SEPARATOR} {human}"
        elif code:
            record["display_label"] = code
        elif human:
            record["display_label"] = human
        else:
            record["display_label"] = cleaned

        results.append(record)

    return results


def store(connection: sqlite3.Connection, records: list[dict]) -> None:
    connection.executemany("""
        INSERT INTO classified
        (row_key, title, url, ext, bytes, canonical_code, session, body, subtype,
         doc_number, revision, language, language_conf, language_method, folder,
         display_label, human_title, identity_source, excluded_reason,
         document_group, thread, submitter)
        VALUES (:row_key,:title,:url,:ext,:bytes,:canonical_code,:session,:body,
                :subtype,:doc_number,:revision,:language,:language_conf,
                :language_method,:folder,:display_label,:human_title,
                :identity_source,:excluded_reason,:document_group,:thread,:submitter)
    """, [{k: v for k, v in r.items() if k not in ("extra_codes", "collections")}
          for r in records])

    connection.executemany(
        "INSERT OR IGNORE INTO document_collections (row_key, collection, source) VALUES (?,?,?)",
        [(r["row_key"], collection, source)
         for r in records for collection, source in r["collections"].items()],
    )

    code_rows = []
    for record in records:
        if record["canonical_code"]:
            code_rows.append((record["row_key"], record["canonical_code"],
                              record["session"], record["body"], 1))
        for extra in record["extra_codes"]:
            parts = parse_code(extra)
            if parts:
                code_rows.append((record["row_key"], extra,
                                  parts["session"], parts["body"], 0))
    connection.executemany(
        "INSERT OR IGNORE INTO document_codes (row_key, code, session, body, is_primary) "
        "VALUES (?,?,?,?,?)", code_rows)
    connection.commit()


# ---------------------------------------------------------------------------

def report(connection: sqlite3.Connection) -> None:
    def rows(sql, params=()):
        return connection.execute(sql, params).fetchall()

    total = rows("SELECT COUNT(*) FROM classified")[0][0]

    print("=" * 72)
    print("CLASSIFICATION REPORT")
    print("=" * 72)

    print("\nHow each document was identified:")
    for source, count in rows("""SELECT identity_source, COUNT(*) FROM classified
                                 GROUP BY identity_source ORDER BY COUNT(*) DESC"""):
        print(f"  {source:<20} {count:>6,}  ({100*count/total:.1f}%)")

    print("\nDocuments per session (top level of the hierarchy):")
    session_rows = rows("""SELECT session, COUNT(*) FROM classified
                           WHERE session IS NOT NULL GROUP BY session ORDER BY session""")
    line = "  "
    for session, count in session_rows:
        line += f"S{session}:{count:<5} "
        if len(line) > 66:
            print(line); line = "  "
    if line.strip():
        print(line)
    total_sessioned = sum(c for _, c in session_rows)
    print(f"  -> {total_sessioned:,} documents placed in the session hierarchy")

    docs = rows("SELECT COUNT(DISTINCT document_group) FROM classified")[0][0]
    print(f"\nFiles: {total:,}  ->  Documents: {docs:,}  "
          f"({total/max(docs,1):.1f} files per document)")
    print("  Variants (languages, re-uploads, revisions) group under one entry.")

    print("\nTop-level folders (files / documents):")
    for folder, files, groups in rows("""
            SELECT folder, COUNT(*), COUNT(DISTINCT document_group) FROM classified
            WHERE session IS NULL GROUP BY folder ORDER BY COUNT(*) DESC"""):
        print(f"  {folder:<34} {files:>6,} / {groups:>6,}")
    folder_count = rows("SELECT COUNT(DISTINCT folder) FROM classified")[0][0]
    print(f"  -> {folder_count} folders in total")

    print("\nCollections — how colleagues will actually browse:")
    for collection, count in rows("""SELECT collection, COUNT(*) FROM document_collections
                                     GROUP BY collection ORDER BY COUNT(*) DESC"""):
        print(f"  {collection:<34} {count:>6,}")
    multi = rows("""SELECT COUNT(*) FROM (SELECT row_key FROM document_collections
                    GROUP BY row_key HAVING COUNT(*) > 1)""")[0][0]
    print(f"  ({multi:,} documents appear in more than one collection)")

    print("\nLanguage distribution:")
    for language, count in rows("""SELECT COALESCE(language,'(undetected)'), COUNT(*)
                                   FROM classified GROUP BY 1 ORDER BY COUNT(*) DESC"""):
        print(f"  {language:<14} {count:>6,}")

    low = rows("SELECT COUNT(*) FROM classified WHERE language_conf > 0 AND language_conf < 0.8")[0][0]
    print(f"  ({low:,} detected by an ambiguous single-letter suffix — "
          f"will be confirmed from document content in Step 5)")

    joint = rows("SELECT COUNT(DISTINCT row_key) FROM document_codes WHERE is_primary = 0")[0][0]
    print(f"\nJoint documents (listed under more than one body): {joint:,}")

    unclassified = rows("SELECT COUNT(*) FROM classified WHERE folder = 'Other'")[0][0]
    print(f"\nOther/ (needs triage): {unclassified:,}  ({100*unclassified/total:.1f}%)")

    print("\nLargest unclassified groups (candidates for new rules):")
    counter = Counter()
    for (title,) in rows("SELECT title FROM classified WHERE folder = 'Other'"):
        token = re.split(r"[-_\s.()]+", title.strip())[0].lower()
        counter[token] += 1
    for token, count in counter.most_common(12):
        if count > 5:
            print(f"  {token:<24} {count:>5}")

    print("\n" + "=" * 72)


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify the ISA document corpus")
    parser.add_argument("--folder", help="list documents in one folder")
    parser.add_argument("--sample", type=int, default=0, help="show N sample classifications")
    args = parser.parse_args()

    connection = sqlite3.connect(DB_PATH)

    if args.folder:
        for label, title, folder in connection.execute(
            "SELECT display_label, title, folder FROM classified WHERE folder LIKE ? LIMIT 60",
            (f"{args.folder}%",)
        ):
            print(f"  {folder:<32} {label[:60]}")
        return

    print("Classifying...")
    init_tables(connection)
    records = classify_all(connection)
    store(connection, records)
    print(f"Classified {len(records):,} documents\n")
    report(connection)

    if args.sample:
        print(f"\nSample of {args.sample} classifications:")
        for label, folder, language, source in connection.execute(
            "SELECT display_label, folder, language, identity_source FROM classified "
            "ORDER BY RANDOM() LIMIT ?", (args.sample,)
        ):
            print(f"  [{folder:<28}] {(language or '--'):<3} {source:<16} {label[:56]}")

    connection.close()


if __name__ == "__main__":
    main()
