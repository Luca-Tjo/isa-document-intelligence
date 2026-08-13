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

    # Body and number only, with no session at all: `ltc-3-ru` is ISBA/26/LTC/3,
    # `ltc-7-a` is ISBA/25/LTC/7 (a/c/e/f/r/s being ISA's language letters), and
    # `ltc9-rev1` is ISBA/21/LTC/9/Rev.1. Fourteen genuine ISA documents were
    # demoted before this case was handled, found when a later classification
    # pass called ISA's own LTC recommendations "external".
    #
    # ANCHORED deliberately. An unanchored "ltc3" would also match a file named
    # `ltc3-comments-germany`, which is exactly the kind of file that SHOULD be
    # demoted.
    match = re.match(r"^ISBA/\d+/([A-Z]+)/(\d+)(.*)$", code)
    if match:
        body, number, tail = match.groups()
        stem = normalise(f"{body}{number}{tail}")
        if stem and normalised_title.startswith(stem):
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


def gather_review_detail(connection: sqlite3.Connection, data: dict) -> dict:
    """
    Add what a person needs to JUDGE each file: a link to open it, and the
    sentence in which the code appears.

    Luca's point, and it is right: a document that MENTIONS a code is not
    necessarily ABOUT that document. Seeing the surrounding sentence is the
    difference between "comments on the draft regulations" and a passing
    reference in a footnote.
    """
    keys = [entry["row_key"] for entry in data["demote"]]
    if not keys:
        return data
    placeholders = ",".join("?" * len(keys))

    paths = {}
    for row_key, sha, local_path, ext in connection.execute(f"""
        SELECT c.row_key, d.sha256, b.local_path, b.ext
        FROM classified c
        JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN blobs b ON b.sha256 = d.sha256
        WHERE c.row_key IN ({placeholders})""", keys):
        paths[row_key] = (sha, local_path, ext)

    # Page 1 carries the citation in every case examined.
    shas = [v[0] for v in paths.values() if v[0]]
    page_text = {}
    if shas:
        sha_placeholders = ",".join("?" * len(shas))
        for sha, text in connection.execute(
                f"SELECT sha256, text FROM pages WHERE page_no = 1 "
                f"AND sha256 IN ({sha_placeholders})", shas):
            page_text[sha] = text or ""

    for entry in data["demote"]:
        sha, local_path, ext = paths.get(entry["row_key"], (None, None, None))
        entry["sha"] = sha
        entry["ext"] = ext
        path = (local_path or "").replace("\\", "/")
        if path.startswith("data/"):
            path = path[len("data/"):]      # the page sits inside data/
        entry["path"] = path

        text = " ".join(page_text.get(sha, "").split())
        entry["context"] = ""
        if text and entry["code"]:
            # Match the code however it is punctuated in the running text.
            pattern = re.escape(entry["code"]).replace(r"/", r"\s*/\s*")
            found = re.search(pattern, text, re.IGNORECASE)
            if found:
                start = max(0, found.start() - 150)
                entry["context"] = text[start:found.end() + 150]
            else:
                entry["context"] = text[:260]

    # The files that KEPT each code - the genuine documents, for comparison.
    codes = sorted({entry["code"] for entry in data["demote"]})
    genuine = {}
    if codes:
        code_placeholders = ",".join("?" * len(codes))
        for code, title, language, source, local_path in connection.execute(f"""
            SELECT c.canonical_code, c.title, c.language, c.identity_source,
                   b.local_path
            FROM classified c
            LEFT JOIN downloads d ON d.row_key = c.row_key
            LEFT JOIN blobs b ON b.sha256 = d.sha256
            WHERE c.canonical_code IN ({code_placeholders})
              AND c.identity_source IN ('catalogue', 'filename_code')""", codes):
            path = (local_path or "").replace("\\", "/")
            if path.startswith("data/"):
                path = path[len("data/"):]
            genuine.setdefault(code, []).append(
                {"title": title, "language": language, "source": source,
                 "path": path})

    data["genuine"] = genuine
    return data


def write_review(data: dict) -> None:
    from collections import defaultdict
    groups = defaultdict(list)
    for entry in data["demote"]:
        groups[entry["code"]].append(entry)

    genuine = data.get("genuine", {})
    esc = html.escape

    parts = ["""<meta charset="utf-8"><title>Citation-code review</title>
<style>
body{font:15px/1.5 system-ui,sans-serif;margin:0;padding:1.5rem 2rem;max-width:1180px}
h1{font-size:1.35rem;margin:0 0 .5rem}
.sum{background:#f4f6f8;padding:1rem 1.2rem;border-radius:8px;margin-bottom:1rem}
.bar{position:sticky;top:0;background:#fff;padding:.7rem 0;border-bottom:2px solid #ddd;
  z-index:9;display:flex;gap:.6rem;align-items:center;flex-wrap:wrap}
button{font:inherit;padding:.32rem .7rem;border:1px solid #bbb;background:#fff;
  border-radius:5px;cursor:pointer}
button:hover{background:#f0f0f0}
h2{font-size:1.02rem;margin:1.8rem 0 .3rem;border-bottom:2px solid #ddd;padding-bottom:.25rem}
.real{background:#eef7ee;border-left:3px solid #4a4;padding:.5rem .8rem;margin:.4rem 0 .7rem;
  font-size:.86rem;border-radius:0 5px 5px 0}
.row{border-bottom:1px solid #eee;padding:.55rem .2rem;display:grid;
  grid-template-columns:2.2rem 1fr auto;gap:.6rem;align-items:start}
.row.mk-real{background:#eef7ee} .row.mk-unrel{background:#fdf0f0} .row.mk-note{background:#fffbe8}
.lang{color:#777;font-size:.78rem;text-transform:uppercase;padding-top:.15rem}
.name{font-family:ui-monospace,monospace;font-size:.86rem;word-break:break-word}
.name a{color:#0645ad;text-decoration:none} .name a:hover{text-decoration:underline}
.ctx{color:#555;font-size:.82rem;margin-top:.25rem;line-height:1.45;
  border-left:2px solid #e0e0e0;padding-left:.6rem}
.ctx b{background:#ffe9a8;font-weight:600;padding:0 .1rem}
.acts{display:flex;gap:.3rem;white-space:nowrap}
.acts button{font-size:.76rem;padding:.2rem .45rem}
.on{background:#333;color:#fff;border-color:#333}
.src{color:#999;font-size:.74rem}
.count{color:#888;font-weight:400}
</style>"""]

    parts.append("<h1>Files that lost a document code</h1>")
    parts.append(
        f"<div class=sum><b>{len(data['demote']):,} files</b> across "
        f"<b>{len(groups):,} codes</b>. Each kept its code as "
        f"<code>relates_to</code> &mdash; nothing was deleted.<br>"
        "The <b>green box</b> is the genuine document for that code. The rows "
        "beneath are the files that were claiming it.<br>"
        "Click a filename to open the actual file. The quoted text shows "
        "<b>where the code appears</b> in it &mdash; that is what tells you "
        "whether the file is <i>about</i> the document or merely mentions it."
        "</div>")

    parts.append("<div class=bar>"
                 "<b>Mark anything wrong:</b>"
                 "<span class=src>&nbsp;IS THE DOC = wrongly demoted &nbsp;&middot;&nbsp; "
                 "NOT RELATED = not about this document either</span>"
                 "<span style='flex:1'></span>"
                 "<button id=export>Export feedback</button>"
                 "<button id=clear>Clear</button>"
                 "<span id=tally class=src></span></div>")

    for code, entries in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        parts.append(f"<h2>{esc(code)} <span class=count>&mdash; "
                     f"{len(entries)} files claiming this code</span></h2>")

        real = genuine.get(code, [])
        if real:
            links = " &nbsp; ".join(
                f"<a href=\"{esc(r['path'])}\" target=_blank>"
                f"{esc((r['language'] or '?').upper())}</a>" if r["path"]
                else esc((r["language"] or "?").upper())
                for r in sorted(real, key=lambda r: r["language"] or "z"))
            parts.append(f"<div class=real><b>Genuine document:</b> "
                         f"{esc(real[0]['title'] or '')[:80]} "
                         f"<span class=src>({real[0]['source']})</span><br>"
                         f"open: {links}</div>")

        for entry in sorted(entries, key=lambda e: (e["title"] or "").lower()):
            key = f"{code}|{entry['title']}"
            name = esc((entry["title"] or "")[:96])
            link = (f"<a href=\"{esc(entry['path'])}\" target=_blank>{name}</a>"
                    if entry.get("path") else name)

            context = esc(entry.get("context") or "")
            if context and entry["code"]:
                context = re.sub(
                    f"({re.escape(esc(entry['code']))})", r"<b>\1</b>",
                    context, flags=re.IGNORECASE)
            context = f"<div class=ctx>&hellip;{context}&hellip;</div>" if context else ""

            parts.append(
                f"<div class=row data-k=\"{esc(key)}\">"
                f"<div class=lang>{esc(entry['language'] or '?')}</div>"
                f"<div><div class=name>{link}</div>{context}</div>"
                f"<div class=acts>"
                f"<button data-a=real>is the doc</button>"
                f"<button data-a=unrel>not related</button>"
                f"<button data-a=note>note</button>"
                f"</div></div>")

    parts.append("""
<script>
// Feedback lives in the browser's local storage, so it survives closing the
// page. Nothing is sent anywhere; "Export feedback" writes a file.
const marks = JSON.parse(localStorage.getItem('isaCiteMarks') || '{}');

function paint(row){
  const m = marks[row.dataset.k];
  row.className = 'row' + (m ? ' mk-' + (m.a === 'note' ? 'note' : m.a) : '');
  row.querySelectorAll('.acts button').forEach(b =>
    b.classList.toggle('on', !!m && m.a === b.dataset.a));
  let existing = row.querySelector('.usernote');
  if (m && m.text) {
    if (!existing) {
      existing = document.createElement('div');
      existing.className = 'usernote ctx';
      row.children[1].appendChild(existing);
    }
    existing.textContent = 'Your note: ' + m.text;
  } else if (existing) existing.remove();
}

function tally(){
  const n = Object.keys(marks).length;
  document.getElementById('tally').textContent = n ? n + ' marked' : '';
}

document.querySelectorAll('.row').forEach(row => {
  row.querySelectorAll('.acts button').forEach(button => {
    button.onclick = () => {
      const key = row.dataset.k, action = button.dataset.a;
      if (action === 'note') {
        const text = prompt('Note for this file:', (marks[key] || {}).text || '');
        if (text === null) return;
        if (text.trim()) marks[key] = {a: 'note', text: text.trim()};
        else delete marks[key];
      } else if (marks[key] && marks[key].a === action) {
        delete marks[key];                       // clicking again clears it
      } else {
        marks[key] = {a: action};
      }
      localStorage.setItem('isaCiteMarks', JSON.stringify(marks));
      paint(row); tally();
    };
  });
  paint(row);
});
tally();

document.getElementById('clear').onclick = () => {
  if (!Object.keys(marks).length) { alert('Nothing marked yet.'); return; }
  if (!confirm('Clear all marks? There is no undo.')) return;
  for (const k of Object.keys(marks)) delete marks[k];
  localStorage.removeItem('isaCiteMarks');
  document.querySelectorAll('.row').forEach(paint); tally();
};

document.getElementById('export').onclick = () => {
  const entries = Object.entries(marks);
  if (!entries.length) { alert('Nothing marked yet.'); return; }
  const lines = ['ISA citation-code review', new Date().toISOString().slice(0,10), ''];
  const label = {real: 'IS THE DOCUMENT', unrel: 'NOT RELATED', note: 'NOTE'};
  for (const [key, m] of entries) {
    const [code, title] = key.split('|');
    lines.push(`${label[m.a]}  ${code}  <-  ${title}`);
    if (m.text) lines.push(`    ${m.text}`);
  }
  const blob = new Blob([lines.join('\\n')], {type: 'text/plain'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'isa-citation-feedback.txt';
  a.click();
};
</script>""")

    REVIEW.write_text("\n".join(parts), encoding="utf-8")
    print(f"Wrote {REVIEW}")
    print(f"  {len(data['demote']):,} files across {len(groups):,} codes")
    print(f"  genuine documents shown for {len(genuine):,} of them")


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
    parser.add_argument("--restore", action="store_true",
                        help="give back codes to rows the guards now protect")
    args = parser.parse_args()

    if args.restore:
        # A demotion that a guard would now catch was a mistake. Because the
        # code was moved to relates_to rather than deleted, it can simply be
        # put back.
        connection = sqlite3.connect(str(DB), timeout=30)
        rows = connection.execute("""
            SELECT row_key, relates_to, title, human_title
            FROM classified
            WHERE relates_to IS NOT NULL AND relates_to != ''""").fetchall()
        restore = [r for r in rows if filename_supports(r[1], r[2])]

        print(f"restoring {len(restore)} of {len(rows)} demoted rows\n")
        for _, code, title, _ in restore:
            print(f"   {title[:34]:36} -> {code}")
        if not restore:
            return

        connection.executemany("""
            UPDATE classified
            SET canonical_code = relates_to, relates_to = NULL,
                chatbot_eligible = 1,
                display_label = relates_to ||
                    (CASE WHEN human_title IS NOT NULL
                          THEN ' – ' || human_title ELSE '' END)
            WHERE row_key = ?""", [(r[0],) for r in restore])
        connection.commit()
        print(f"\nrestored {len(restore)} rows")
        print("their passages must be re-uploaded to D1 separately")
        connection.close()
        return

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
