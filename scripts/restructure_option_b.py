"""
Rebuild the folder structure from document CONTENT (Option B).

WHY A REWRITE
-------------
The previous subject folders were derived from filenames and titles, which is
why they became unnavigable: a filename says almost nothing about what a
document is for. Every document's full text is now extracted, so grouping can be
driven by what documents actually say.

TARGET
------
    Sessions/                                left as-is; it already works
    Member-and-Stakeholder-Submissions/      by country / organisation
    Protection-of-the-Marine-Environment/
        REMPs/{region}/
        Environmental-Impact-Assessments/
        Environmental-Thresholds/
    Mining-Code-and-Regulations/
    Contractor-Submissions/{mineral}/
    Workshops/
    Capacity-Development-and-Training/
    Marine-Scientific-Research/
    Technical-Studies-and-Publications/
    Legal-and-Governing-Texts/
    Internal-and-Administrative/

CHATBOT ELIGIBILITY
-------------------
Member-and-Stakeholder-Submissions is browse-only. Individual country and NGO
comments should not answer questions as though they were ISA's position — that
is the difference between "the Authority decided" and "one delegation proposed".
The split is structural, so it can be seen rather than having to be trusted.

Usage:
    python scripts/restructure_option_b.py            # measure
    python scripts/restructure_option_b.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# How much of a document to read. The opening pages carry the title, subject and
# purpose; later pages drift into annexes and tables that mislead scoring.
READ_CHARS = 6000

# --------------------------------------------------------------------------
# Regions and minerals, drawn from the document text
# --------------------------------------------------------------------------

REGIONS = [
    ("Clarion-Clipperton-Zone", r"clarion[- ]?clipperton|\bCCZ\b"),
    ("Mid-Atlantic-Ridge",      r"mid[- ]?atlantic ridge|\bMAR\b(?![A-Z])"),
    ("Northwest-Pacific",       r"north[- ]?west(ern)? pacific|\bNWP\b"),
    ("Indian-Ocean",            r"indian ocean|central indian"),
    ("South-Atlantic",          r"south atlantic"),
]

MINERALS = [
    ("Polymetallic-Nodules",   r"polymetallic nodule|manganese nodule"),
    ("Polymetallic-Sulphides", r"polymetallic sulphide|polymetallic sulfide|"
                               r"seafloor massive sulphide"),
    ("Cobalt-Rich-Crusts",     r"cobalt[- ]rich|ferromanganese crust"),
]

# --------------------------------------------------------------------------
# Topics. Ordered: the first that scores above threshold wins, so specific
# subjects precede general ones.
# --------------------------------------------------------------------------

TOPICS = [
    ("Protection-of-the-Marine-Environment/REMPs", [
        r"regional environmental management plan", r"\bREMP\b",
    ], 1),
    ("Protection-of-the-Marine-Environment/Environmental-Impact-Assessments", [
        r"environmental impact (assessment|statement)", r"\bEIA\b", r"\bEIS\b",
        r"impact reference zone", r"preservation reference zone",
    ], 2),
    ("Protection-of-the-Marine-Environment/Environmental-Thresholds", [
        r"environmental threshold", r"threshold value", r"serious harm",
        r"environmental quality objective",
    ], 2),
    ("Protection-of-the-Marine-Environment", [
        r"protection and preservation of the marine environment",
        r"marine environment", r"biodiversity", r"ecosystem",
        r"environmental management (strategy|system)",
    ], 3),
    ("Contractor-Submissions", [
        r"annual report.{0,40}contractor", r"plan of work for exploration",
        r"exploration contract", r"contractor.{0,30}(report|activities)",
        r"periodic review of the implementation",
    ], 2),
    ("Mining-Code-and-Regulations", [
        r"draft regulation", r"exploitation regulation", r"mining code",
        r"regulations on prospecting", r"standards? and guidelines",
        r"recommendations for the guidance",
    ], 2),
    ("Workshops", [
        r"\bworkshop\b", r"expert (meeting|group meeting)", r"seminar",
    ], 2),
    ("Capacity-Development-and-Training", [
        r"training programme", r"capacity[- ]building", r"capacity development",
        r"internship", r"scholarship", r"endowment fund", r"fellowship",
    ], 2),
    ("Marine-Scientific-Research", [
        r"marine scientific research", r"taxonomic", r"biodiversity survey",
        r"deep[- ]sea (biology|ecology|species)", r"oceanograph",
        r"geological model",
    ], 2),
    ("Technical-Studies-and-Publications", [
        r"technical study", r"briefing paper", r"^study of", r"brochure",
    ], 1),
    ("Legal-and-Governing-Texts", [
        r"rules of procedure", r"headquarters agreement", r"protocol on privileges",
        r"United Nations Convention on the Law of the Sea",
        r"1994 agreement", r"statute of the",
    ], 2),
    ("Internal-and-Administrative", [
        r"staff regulation", r"financial regulation", r"budget of the authority",
        r"scale of assessment", r"audit", r"secretary-general.{0,20}bulletin",
        r"administrative instruction", r"terms of reference",
    ], 2),

    # --- categories found by reading the Unsorted pile ---------------------
    # These dominated it: 1,354 letters, 877 notes verbales, 1,496 documents
    # about membership and elections, 272 nominations. No rule existed for any
    # of them, which is why 40% fell through.

    ("Membership-and-Elections", [
        r"election (of|to fill)", r"credentials", r"membership of the",
        r"provisional membership", r"vacancy on the", r"list of candidates",
        r"members? in arrears", r"voting rights", r"nomination.{0,30}(candidate|member)",
        r"composition of the",
    ], 1),

    ("Correspondence", [
        r"note verbale", r"letter dated", r"addressed to the (secretary|president)",
        r"has the honour to (transmit|inform|refer)", r"presents? (his|its) compliments",
        r"communication (from|dated)",
    ], 1),

    ("Legal-and-Governing-Texts", [
        r"decision of the (council|assembly)", r"draft decision",
        r"resolution (of|adopted)", r"^decision relating to",
    ], 1),

    ("Internal-and-Administrative", [
        r"nomination (form|and recommendation)", r"application form",
        r"vacancy announcement", r"call for (applications|proposals|interest)",
        r"programme of work", r"provisional agenda", r"^agenda\b",
        r"journal of the", r"information note", r"side event",
    ], 1),
]

COMPILED = [(folder, [re.compile(p, re.I) for p in pats], threshold)
            for folder, pats, threshold in TOPICS]

# --------------------------------------------------------------------------
# Submissions — comments and proposals rather than ISA's own texts
# --------------------------------------------------------------------------

SUBMISSION_SIGNALS = re.compile(
    r"submitted by|submission (by|from|of)|comments? (by|from|on behalf)|"
    r"proposal (by|from|submitted)|intervention|statement (by|on behalf of)|"
    r"textual proposal|delegation of|on behalf of the government",
    re.IGNORECASE)


# --------------------------------------------------------------------------
# Who submitted it
#
# Interventions and written submissions are the same act, so they share a
# folder, subfoldered by stakeholder and then by session:
#
#     Member-and-Stakeholder-Submissions/Germany/Session-27/
#
# Names come from ISA's own dr_submitter taxonomy where possible — 46 official
# spellings — rather than from whatever sits beside a DR number in a filename,
# which produced "Ger" and "Iucn Intervention On".
# --------------------------------------------------------------------------

ALIASES = {
    "ger": "Germany", "deu": "Germany", "uk": "United Kingdom",
    "gbr": "United Kingdom", "usa": "United States", "us": "United States",
    "nl": "Netherlands", "rok": "Republic of Korea", "kor": "Republic of Korea",
    "fsm": "Micronesia", "dscc": "Deep Sea Conservation Coalition",
    "dosi": "Deep-Ocean Stewardship Initiative", "pew": "Pew Charitable Trusts",
    "iucn": "IUCN", "wwf": "WWF", "acops": "ACOPS",
    "nori": "Nauru Ocean Resources", "gsr": "Global Sea Mineral Resources",
    "bgr": "BGR (Germany)", "ifremer": "Ifremer (France)",
    "comra": "COMRA (China)", "isba": None, "isa": None, "statement": None,
}

STOP = {"statement", "intervention", "draft", "final", "clean", "rev", "text",
        "annex", "item", "part", "session", "council", "assembly", "note"}


def build_stakeholder_index(connection) -> list[str]:
    """ISA's official submitter names, longest first so specific ones win."""
    names = [row[0] for row in connection.execute(
        "SELECT name FROM cms_terms WHERE taxonomy = 'dr_submitter'") if row[0]]
    return sorted(set(names), key=len, reverse=True)


def find_stakeholder(text: str, filename: str, official: list[str]) -> str | None:
    haystack = f"{filename} {text[:1500]}"
    for name in official:
        if len(name) > 3 and re.search(rf"\b{re.escape(name)}\b", haystack, re.I):
            return name

    match = re.match(r"^([A-Za-z][A-Za-z\-_ ]{1,28}?)[-_ .]", (filename or "").strip())
    if not match:
        return None
    token = match.group(1).strip().lower().replace("_", " ")
    if token in ALIASES:
        return ALIASES[token]
    if token in STOP or len(token) < 3:
        return None
    return token.title()


def score(text: str, patterns: list[re.Pattern]) -> int:
    return sum(1 for p in patterns if p.search(text))


def find(text: str, table) -> str | None:
    best, hits = None, 0
    for name, pattern in table:
        n = len(re.findall(pattern, text, re.I))
        if n > hits:
            best, hits = name, n
    return best


INTERVENTION = re.compile(
    r"intervention|general statement|oral statement|statement (by|on behalf of)",
    re.IGNORECASE)


def classify(text: str, title: str, submitter: str | None,
             session: int | None = None, official: list[str] | None = None,
             filename: str = "", published: str | None = None) -> tuple[str, bool]:
    """Return (folder, chatbot_eligible)."""
    head = (text or "")[:READ_CHARS]
    combined = f"{title}\n{head}"

    # A submission carries a named author and submission language. Interventions
    # belong here too — spoken or written, it is the same act by the same actor.
    # Browse-only: one delegation's proposal is not the Authority's position.
    is_submission = (
        submitter
        or len(SUBMISSION_SIGNALS.findall(combined[:2500])) >= 2
        or INTERVENTION.search(f"{title} {filename}")
    )
    # Observer-status applications are their own thing: organisations asking to
    # attend, not stakeholders commenting on policy. ISA processes them per
    # session, so they group by YEAR — matching how ISA dates the rest of its
    # non-session material.
    if re.search(r"observer status|application.{0,40}observer|"
                 r"request.{0,30}observer status", combined[:2500], re.I):
        year = (published or "")[:4]
        return (f"Observer-Applications/{year}" if year.isdigit()
                else "Observer-Applications"), True

    if is_submission:
        folder = "Member-and-Stakeholder-Submissions"
        who = submitter or find_stakeholder(head, filename or title, official or [])
        if who:
            folder += "/" + re.sub(r"[^\w\- ]", "", who).strip().replace(" ", "-")
            if session:
                folder += f"/Session-{session}"
        return folder, False

    for folder, patterns, threshold in COMPILED:
        if score(combined, patterns) >= threshold:
            if folder.endswith("REMPs"):
                region = find(combined, REGIONS)
                return (f"{folder}/{region}" if region else folder), True
            if folder == "Contractor-Submissions":
                mineral = find(combined, MINERALS)
                return (f"{folder}/{mineral}" if mineral else folder), True
            return folder, True

    return "Unsorted", True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)

    official = build_stakeholder_index(connection)

    rows = connection.execute("""
        SELECT cl.row_key, cl.title, cl.human_title, cl.folder, cl.submitter,
               cl.session, cl.publication_date,
               (SELECT group_concat(p.text, ' ')
                FROM pages p JOIN downloads d ON d.sha256 = p.sha256
                WHERE d.row_key = cl.row_key AND p.page_no <= 3) AS text
        FROM classified cl
        WHERE cl.folder NOT LIKE 'Sessions/%' AND cl.folder != '_Excluded'
    """).fetchall()

    updates = []
    landed = Counter()
    ineligible = 0

    for (row_key, filename, title, old_folder, submitter, session,
         published, text) in rows:
        folder, eligible = classify(text or "", title or filename or "", submitter,
                                    session, official, filename or "", published)
        landed[folder] += 1
        if not eligible:
            ineligible += 1
        updates.append((folder, 1 if eligible else 0, row_key))

    total = len(rows)
    print(f"Documents outside Sessions/: {total:,}\n")
    for folder, count in landed.most_common():
        print(f"  {folder:<58} {count:>6,}")
    print(f"\n  browse-only (excluded from the chatbot): {ineligible:,} "
          f"({100*ineligible/max(total,1):.0f}%)")
    print(f"  unsorted: {landed['Unsorted']:,}")

    if args.apply:
        try:
            connection.execute(
                "ALTER TABLE classified ADD COLUMN chatbot_eligible INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        connection.executemany(
            "UPDATE classified SET folder = ?, chatbot_eligible = ? WHERE row_key = ?",
            updates)
        # Session documents are ISA's own record and always answerable.
        connection.execute(
            "UPDATE classified SET chatbot_eligible = 1 WHERE folder LIKE 'Sessions/%'")
        connection.commit()
        print("\nApplied.")
    else:
        print("\nMeasurement only — pass --apply to write these.")

    connection.close()


if __name__ == "__main__":
    main()
