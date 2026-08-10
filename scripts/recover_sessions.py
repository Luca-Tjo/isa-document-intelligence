"""
Recover session numbers for documents whose code carries none.

WHY
---
Some ISA codes omit the session: ISBA/A/L.1/Rev.1 rather than ISBA/1/A/L.1/Rev.1.
Those documents cannot be placed in the session hierarchy from their code alone,
so Session 1 appeared to have no English documents when in fact its English
version was filed under Publications.

The session IS stated on the page — "First session (Second part)",
"Twenty-seventh session", "27TH SESSION" — so it can be read from the text,
including from pages recovered by OCR.

Usage:
    python scripts/recover_sessions.py            # measure
    python scripts/recover_sessions.py --apply    # write
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classify import CONFIG, folder_for  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

MAX_SESSION = 31

ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
    "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11,
    "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15,
    "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
    "twentieth": 20, "thirtieth": 30,
    # French
    "première": 1, "premiere": 1, "deuxième": 2, "troisième": 3, "quatrième": 4,
    "cinquième": 5, "sixième": 6, "septième": 7, "huitième": 8, "neuvième": 9,
    "dixième": 10, "onzième": 11, "douzième": 12, "treizième": 13,
    "quatorzième": 14, "quinzième": 15, "seizième": 16, "vingtième": 20,
    # Spanish
    "primer": 1, "primero": 1, "segundo": 2, "tercer": 3, "tercero": 3,
    "cuarto": 4, "quinto": 5, "sexto": 6, "séptimo": 7, "octavo": 8,
    "noveno": 9, "décimo": 10, "vigésimo": 20, "trigésimo": 30,
}

# Compound English ordinals: "twenty-fifth", "thirty-first"
TENS = {"twenty": 20, "thirty": 30}
UNITS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
         "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9}

SESSION_WORD = r"(?:session|période\s+de\s+sessions|per[íi]odo\s+de\s+sesiones)"

PATTERNS = [
    # "27th session", "27TH SESSION"
    (re.compile(rf"\b(\d{{1,2}})\s*(?:st|nd|rd|th|e|º|ª)?\s+{SESSION_WORD}", re.I), "numeric"),
    # "twenty-seventh session", "First session"
    (re.compile(rf"\b((?:twenty|thirty)[-\s])?([a-zà-ÿ]+)\s+{SESSION_WORD}", re.I), "word"),
    # "session 27"
    (re.compile(rf"{SESSION_WORD}\s+(\d{{1,2}})\b", re.I), "numeric_after"),
]


def parse_session(text: str) -> int | None:
    head = (text or "")[:1200]
    for pattern, kind in PATTERNS:
        for match in pattern.finditer(head):
            if kind in ("numeric", "numeric_after"):
                value = int(match.group(1))
            else:
                tens_word = (match.group(1) or "").strip("- ").lower()
                unit_word = match.group(2).lower()
                if tens_word:
                    if tens_word not in TENS or unit_word not in UNITS:
                        continue
                    value = TENS[tens_word] + UNITS[unit_word]
                else:
                    if unit_word not in ORDINALS:
                        continue
                    value = ORDINALS[unit_word]
            if 1 <= value <= MAX_SESSION:
                return value
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB)

    rows = connection.execute("""
        SELECT cl.row_key, cl.title, cl.canonical_code, cl.folder, cl.display_label,
               p.text
        FROM classified cl
        JOIN downloads d ON d.row_key = cl.row_key
        JOIN pages p     ON p.sha256 = d.sha256 AND p.page_no = 1
        WHERE cl.session IS NULL AND cl.folder != '_Excluded'
    """).fetchall()

    # A code already in canonical form but missing its session: ISBA/A/L.1/Rev.1
    BODY_IN_CODE = re.compile(r"^ISBA/(A|C|LTC|FC)/", re.I)

    # Sessionless codes usually have no canonical_code at all, because the
    # classifier could not build one without a session. The filename still
    # carries body and number — "isba-a-l1-rev1", "ISBA_A_L1_REV1" — so with the
    # session read from the page the full code can be assembled.
    SESSIONLESS_FILENAME = re.compile(
        r"^isba[-_ ]?(a|c|ltc|fc)[-_ ]?"
        r"(?:(l|crp|inf|wp)[-_ .]?)?(\d+)"
        r"(?:[-_ ]?(rev|add|corr)[-_ .]?(\d+))?"
        r"(?:[-_ ]?(rev|add|corr)[-_ .]?(\d+))?",
        re.IGNORECASE)

    def code_from_filename(name: str, session: int) -> tuple[str, str] | None:
        """Build a full code and body from a sessionless filename."""
        match = SESSIONLESS_FILENAME.match((name or "").strip())
        if not match:
            return None
        body = match.group(1).upper()
        subtype = (match.group(2) or "").upper()
        number = int(match.group(3))
        code = f"ISBA/{session}/{body}/"
        code += f"{subtype}.{number}" if subtype else str(number)
        # Revisions/addenda, in the order they appear.
        for kind, value in ((match.group(4), match.group(5)),
                            (match.group(6), match.group(7))):
            if kind and value:
                code += f"/{kind.title()}.{int(value)}"
        return code, body

    updates = []
    moved = 0
    found = Counter()
    examples = []

    for row_key, title, code, folder, label, text in rows:
        session = parse_session(text)
        if not session:
            continue
        found[session] += 1

        new_folder = folder
        new_code = code
        body = None

        if code and BODY_IN_CODE.match(code):
            # ISBA/A/L.1/Rev.1 -> ISBA/1/A/L.1/Rev.1
            body = BODY_IN_CODE.match(code).group(1).upper()
            new_code = code.replace(f"ISBA/{body}/", f"ISBA/{session}/{body}/", 1)
        elif not code:
            built = code_from_filename(title, session)
            if built:
                new_code, body = built

        if body and body in CONFIG["bodies"]:
            new_folder = folder_for({"session": session, "body": body})
            moved += 1
            if len(examples) < 8:
                examples.append((title[:28], str(code), new_code, new_folder))

        if code and new_code != code:
            new_label = label.replace(code, new_code)
        elif not code and new_code:
            # Previously title-only; now it can lead with its code.
            new_label = f"{new_code} – {label}" if label else new_code
        else:
            new_label = label
        updates.append((session, new_code, new_folder, new_label, row_key))

    print(f"Documents with no session: {len(rows):,}")
    print(f"  session found in the text        {len(updates):,} "
          f"({100*len(updates)/max(len(rows),1):.0f}%)")
    print(f"  of those, movable into Sessions/ {moved:,}")

    print("\n  sessions recovered, most common first:")
    for session, count in found.most_common(8):
        print(f"    Session {session:<3} {count:>5}")

    if examples:
        print("\n  examples of documents gaining a session:")
        for title, old, new, dest in examples:
            print(f"    {title:<30} {old} -> {new}")
            print(f"    {'':30} into {dest}")

    if args.apply:
        connection.executemany("""
            UPDATE classified
            SET session = ?, canonical_code = ?, folder = ?, display_label = ?
            WHERE row_key = ?""", updates)
        connection.commit()
        remaining = connection.execute(
            "SELECT COUNT(*) FROM classified WHERE session IS NULL AND folder != '_Excluded'"
        ).fetchone()[0]
        print(f"\nApplied {len(updates):,} updates. {remaining:,} still have no session.")
    else:
        print("\nMeasurement only — pass --apply to write these.")

    connection.close()


if __name__ == "__main__":
    main()
