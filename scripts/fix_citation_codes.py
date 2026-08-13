"""
Strip document codes from files that only CITE them.

THE PROBLEM
-----------
ISBA/25/C/WP.1 was the canonical code of 181 distinct files. Two are the draft
regulations; the rest are comments on them from IUCN, Italy, NORI, OceanCare,
Portugal and the United States. The chatbot cited ISBA/23/C/12 for text that
actually came from files named `Netherlands`, `ROK` and `SJTUEn` - a country's
submission quoted as the Authority's official document.

The code is read from document text. A real ISA document prints its symbol at
the top; a comment letter has none, so the first ISBA code anywhere in it wins,
and in a comment that is always the document being commented on:

    "Further to the invitation by the Secretariat (ISBA/23/C/12), please find
     below the comments of the Kingdom of the Netherlands..."

Restricting extraction to the header fixed this for documents that HAVE a header
symbol. It cannot help where there is none.

THE TEST, AND WHY IT IS FOUR GUARDS AND NOT ONE
-----------------------------------------------
A code is a citation when it was read from TEXT and some other file already owns
it properly. Each guard below was added because a spot-check caught the previous
version demoting genuine documents. None was predicted in advance; all four came
from reading samples.

  1. identity_source  Codes from the catalogue join, the filename parser or the
                      sb-/fm- series are not text-derived at all.

  2. filename support The filename parser missed spellings it should have caught.
                      ISBA_29_FC_2 IS ISBA/29/FC/2; ISBA_A_3 - CH is the Chinese
                      version of ISBA/1/A/3, a sessionless code; sba24c7-s is
                      ISBA/24/C/7 with a typo. 242 files, all genuine.

  3. UN symbol names  ISA names its own published documents by UN symbol number
                      - 2519506E, 2519506F, where the trailing letter is the
                      language. No stakeholder submission is ever named this way,
                      so the text-read code is the document's own.

  4. no rival claim   If no catalogue- or filename-sourced file claims the code,
                      the text-derived one is all there is. This protects the
                      Session 1 and 2 founding documents recovered by OCR -
                      ISBA/1/A/1, ISBA/1/A/5 - whose absence Luca caught by
                      checking isa.org.jm. A blanket rule would delete exactly
                      those.

NOTHING IS DISCARDED. The code moves to `relates_to`. It is wrong as an IDENTITY
and correct as a RELATIONSHIP - `Netherlands` really is about ISBA/23/C/12 - and
it is the link needed to file comments alongside the document they discuss, which
is the folder structure requested on 2026-08-13.

Usage:
    python scripts/fix_citation_codes.py --plan     # show, change nothing
    python scripts/fix_citation_codes.py --review   # write a full HTML list
    python scripts/fix_citation_codes.py --apply    # local database
    python scripts/fix_citation_codes.py --purge-d1 # remove their passages
"""

from __future__ import annotations

import argparse
import html
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
REVIEW = ROOT / "data" / "citation-code-review.html"

TRUSTED_SOURCES = ("catalogue", "filename_code", "session_series")

# ISA's own published documents are named by UN symbol number, with a trailing
# letter for the language: 2519506E, 2519506F, 2606950C.
UN_SYMBOL = re.compile(r"^\s*\d{6,8}\s*[A-Za-z]?\s*$")


def normalise(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def filename_supports(code: str, title: str) -> bool:
    """
    True when the FILENAME itself carries the code, however it is spelt.

    The filename parser recognises a narrower set of spellings than ISA actually
    uses, so a genuine document can reach here unmarked.
    """
    normalised_title = normalise(title)
    normalised_code = normalise(code)
    if not normalised_code or not normalised_title:
        return False
    if normalised_code in normalised_title:
        return True
    # Sessionless form: ISBA/1/A/3 is filed as ISBA_A_3.
    match = re.match(r"^ISBA/\d+/(.*)$", code)
    if match and normalise("ISBA/" + match.group(1)) in normalised_title:
        return True
    # Leading ISBA dropped or mistyped: sba24c7-s.
    if len(normalised_code) > 4 and normalised_code[4:] in normalised_title:
        return True
    return False


def classify_rows(connection: sqlite3.Connection) -> dict:
    trusted_codes = {
        row[0] for row in connection.execute(
            "SELECT DISTINCT canonical_code FROM classified "
            "WHERE canonical_code IS NOT NULL AND canonical_code != '' "
            "AND identity_source IN ('catalogue', 'filename_code')")
    }

    rows = connection.execute("""
        SELECT row_key, canonical_code, title, identity_source, folder,
               language, human_title, display_label, chatbot_eligible
        FROM classified
        WHERE canonical_code IS NOT NULL AND canonical_code != ''
    """).fetchall()

    demote, kept = [], {"source": 0, "filename": 0, "un_symbol": 0, "no_rival": 0}
    for row in rows:
        (row_key, code, title, source, folder, language,
         human_title, label, eligible) = row

        if source in TRUSTED_SOURCES:
            kept["source"] += 1
            continue
        if code not in trusted_codes:
            kept["no_rival"] += 1
            continue
        if filename_supports(code, title):
            kept["filename"] += 1
            continue
        if UN_SYMBOL.match(title or ""):
            kept["un_symbol"] += 1
            continue

        demote.append({
            "row_key": row_key, "code": code, "title": title,
            "source": source, "folder": folder, "language": language,
            "human_title": human_title, "label": label, "eligible": eligible,
        })

    return {"demote": demote, "kept": kept, "trusted_codes": trusted_codes}


def passage_impact(connection: sqlite3.Connection, demote: list[dict]) -> dict:
    if not demote:
        return {"blobs": 0, "passages": 0, "in_d1": 0}
    keys = [d["row_key"] for d in demote]
    placeholders = ",".join("?" * len(keys))
    shas = [r[0] for r in connection.execute(
        f"SELECT DISTINCT sha256 FROM downloads WHERE row_key IN ({placeholders})",
        keys)]
    if not shas:
        return {"blobs": 0, "passages": 0, "in_d1": 0}
    sha_placeholders = ",".join("?" * len(shas))
    passages = connection.execute(
        f"SELECT COUNT(*) FROM chunks WHERE sha256 IN ({sha_placeholders})",
        shas).fetchone()[0]
    in_d1 = connection.execute(
        f"SELECT COUNT(*) FROM d1_sent WHERE chunk_id IN "
        f"(SELECT chunk_id FROM chunks WHERE sha256 IN ({sha_placeholders}))",
        shas).fetchone()[0]
    return {"blobs": len(shas), "passages": passages, "in_d1": in_d1, "shas": shas}


def plan(data: dict, impact: dict) -> None:
    demote, kept = data["demote"], data["kept"]
    print("CODES THAT WOULD BE DEMOTED TO 'relates_to'")
    print("=" * 70)
    print(f"  demote                            {len(demote):,}")
    print("\n  kept, and why:")
    print(f"    code not read from text         {kept['source']:,}")
    print(f"    no rival claimant for the code  {kept['no_rival']:,}")
    print(f"    filename carries the code       {kept['filename']:,}")
    print(f"    named by UN symbol number       {kept['un_symbol']:,}")

    eligible = sum(1 for d in demote if d["eligible"])
    print(f"\n  of the demoted, chatbot-eligible  {eligible:,}")
    print(f"  distinct files (blobs)            {impact['blobs']:,}")
    print(f"  passages                          {impact['passages']:,}")
    print(f"  already in D1, to be removed      {impact['in_d1']:,}")

    from collections import Counter
    print("\n  most-affected codes:")
    for code, n in Counter(d["code"] for d in demote).most_common(10):
        print(f"    {code:26} {n:>4} files")


def write_review(data: dict) -> None:
    from collections import defaultdict
    groups = defaultdict(list)
    for entry in data["demote"]:
        groups[entry["code"]].append(entry)

    parts = ["""<meta charset="utf-8"><title>Citation-code review</title>
<style>
body{font:15px/1.5 system-ui,sans-serif;margin:0;padding:2rem;max-width:1100px}
h1{font-size:1.4rem} h2{font-size:1rem;margin:1.6rem 0 .4rem;
  border-bottom:2px solid #ddd;padding-bottom:.2rem}
table{border-collapse:collapse;width:100%} td{padding:.3rem .6rem;
  border-bottom:1px solid #eee;vertical-align:top}
.n{color:#888;font-variant-numeric:tabular-nums;width:3rem;text-align:right}
.t{font-family:ui-monospace,monospace;font-size:.85rem}
.s{color:#888;font-size:.8rem}
.sum{background:#f6f6f6;padding:1rem;border-radius:6px;margin-bottom:1rem}
</style>"""]
    parts.append(f"<h1>Files that would lose a document code</h1>")
    parts.append(f"<div class=sum><b>{len(data['demote']):,} files</b> across "
                 f"<b>{len(groups):,} codes</b>. Each keeps the code as "
                 f"<code>relates_to</code> &mdash; nothing is deleted. "
                 f"The heading is the code being wrongly claimed; the rows are "
                 f"the files claiming it.</div>")

    for code, entries in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        parts.append(f"<h2>{html.escape(code)} "
                     f"<span class=s>&mdash; {len(entries)} files</span></h2><table>")
        for entry in sorted(entries, key=lambda e: e["title"] or ""):
            parts.append(
                f"<tr><td class=n>{html.escape(entry['language'] or '?')}</td>"
                f"<td class=t>{html.escape((entry['title'] or '')[:90])}</td>"
                f"<td class=s>{html.escape(entry['source'] or '')}</td></tr>")
        parts.append("</table>")

    REVIEW.write_text("\n".join(parts), encoding="utf-8")
    print(f"Wrote {REVIEW}")
    print(f"  {len(data['demote']):,} files across {len(groups):,} codes")


def apply_changes(connection: sqlite3.Connection, demote: list[dict]) -> None:
    columns = {r[1] for r in connection.execute("PRAGMA table_info(classified)")}
    if "relates_to" not in columns:
        connection.execute("ALTER TABLE classified ADD COLUMN relates_to TEXT")
        print("  added column classified.relates_to")

    updates = []
    for entry in demote:
        # The label currently reads "ISBA/25/C/WP.1 - Draft regulations..." on a
        # Pew comment. Fall back to what the file actually is.
        label = entry["human_title"] or entry["title"]
        updates.append((entry["code"], label, entry["row_key"]))

    connection.executemany("""
        UPDATE classified
        SET relates_to = ?, canonical_code = NULL, session = NULL, body = NULL,
            subtype = NULL, doc_number = NULL, chatbot_eligible = 0,
            display_label = ?
        WHERE row_key = ?
    """, updates)
    connection.commit()
    print(f"  updated {len(updates):,} rows")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--review", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--purge-d1", action="store_true")
    args = parser.parse_args()

    read_only = not (args.apply or args.purge_d1)
    connection = sqlite3.connect(
        f"file:{DB}?mode=ro" if read_only else str(DB), uri=read_only, timeout=30)

    data = classify_rows(connection)
    impact = passage_impact(connection, data["demote"])

    if args.review:
        write_review(data)
        return

    if args.apply:
        plan(data, impact)
        print("\napplying...")
        apply_changes(connection, data["demote"])
        connection.close()
        return

    if args.purge_d1:
        import d1
        # Read the affected rows from relates_to, NOT by recomputing the rule.
        # --apply has already cleared canonical_code, so recomputing finds
        # nothing and the purge silently does no work - which it did once.
        chunk_ids = [r[0] for r in connection.execute("""
            SELECT DISTINCT ch.chunk_id
            FROM classified c
            JOIN downloads d ON d.row_key = c.row_key
            JOIN chunks ch   ON ch.sha256 = d.sha256
            WHERE c.relates_to IS NOT NULL AND c.relates_to != ''
        """)]
        if not chunk_ids:
            print("nothing to purge - has --apply been run?")
            return
        connection.close()

        print(f"removing {len(chunk_ids):,} passages from D1")
        d1.refresh_token()
        removed = 0
        from tqdm import tqdm
        progress = tqdm(total=len(chunk_ids), unit="row", ncols=80)
        for start in range(0, len(chunk_ids), 200):
            batch = chunk_ids[start:start + 200]
            values = ",".join(d1.escape(c) for c in batch)
            for table in ("chunks", "chunks_fts"):
                d1.query(f"DELETE FROM {table} WHERE chunk_id IN ({values})")
            removed += len(batch)
            progress.update(len(batch))
        progress.close()
        print(f"  removed {removed:,}")
        return

    plan(data, impact)


if __name__ == "__main__":
    main()
