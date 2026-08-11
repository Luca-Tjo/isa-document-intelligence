"""
Generate a browsable document review — a working prototype of the browser.

Two panes: a folder tree on the left, documents on the right. Language versions
of the same document collapse into one entry, and every file links to the local
PDF so it opens on click.

Earlier versions listed files flat and had nothing to click, which made
spot-checking impossible.

Usage: python scripts/generate_review.py
Output: data/classification-review.html  (open it from the data/ folder so the
        relative links to downloads/ resolve)
"""

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
OUT = ROOT / "data" / "classification-review.html"

LANGUAGE_NAMES = {
    "en": "English", "fr": "French", "es": "Spanish",
    "ru": "Russian", "ar": "Arabic", "ch": "Chinese",
}
LANGUAGE_ORDER = ["en", "fr", "es", "ru", "ar", "ch"]

connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
connection.row_factory = sqlite3.Row

rows = connection.execute("""
    SELECT c.folder, c.document_group, c.display_label, c.title,
           c.canonical_code, c.language, c.publication_date, c.ext,
           c.identity_source, b.local_path
    FROM classified c
    LEFT JOIN downloads d ON d.row_key = c.row_key
    LEFT JOIN blobs b     ON b.sha256  = d.sha256
    WHERE c.folder != '_Excluded'
""").fetchall()

# --- collapse files into documents -----------------------------------------
groups: dict[tuple[str, str], dict] = {}
for row in rows:
    # Group by CODE where there is one. document_group varies with how a
    # document's identity was established — catalogue join versus filename
    # parse — so the same document appeared as several separate entries:
    # ISBA/1/A/L.1/Rev.1 showed three times, each with a few languages.
    # The code is the document's identity, so it is the grouping key.
    key = (row["folder"], row["canonical_code"] or row["document_group"] or row["title"])
    entry = groups.setdefault(key, {
        "folder": row["folder"],
        "code": row["canonical_code"],
        "label": row["display_label"],
        "label_lang": row["language"],
        "date": row["publication_date"],
        "source": row["identity_source"],
        "files": [],
    })
    # Prefer a label that carries a code, and the earliest known date.
    if row["canonical_code"] and not entry["code"]:
        entry["code"] = row["canonical_code"]
        entry["label"] = row["display_label"]
        entry["label_lang"] = row["language"]
    # An English title reads best as the heading for the whole group.
    if row["language"] == "en" and entry["label_lang"] != "en" and row["display_label"]:
        entry["label"] = row["display_label"]
        entry["label_lang"] = "en"
    if row["publication_date"] and not entry["date"]:
        entry["date"] = row["publication_date"]

    path = (row["local_path"] or "").replace("\\", "/")
    if path.startswith("data/"):
        path = path[len("data/"):]          # page sits inside data/
    entry["files"].append({
        "l": row["language"] or "?",
        "p": path,
        "n": row["title"],
        "x": row["ext"],
    })

# --- shape for the browser --------------------------------------------------
documents = []
folder_counts: dict[str, int] = defaultdict(int)

# AI titles carry a language suffix ("… Agenda of the Assembly_es") so a person
# scanning a list can tell versions apart. That belongs on the FILE, not on the
# heading for a group that contains several languages — the pills already show
# which is which. Strip it from group headings.
LANG_SUFFIX = re.compile(r"_(en|fr|es|ru|ar|ch)\s*$", re.IGNORECASE)

for (folder, _), entry in groups.items():
    files = entry["files"]

    # One link per language. A document often has several files for the same
    # language — WordPress re-uploads, or the same text reissued under a new UN
    # symbol — and listing "English English French French" helps nobody. The
    # cleanest-named file wins: no _N re-upload marker, then the longest name,
    # which tends to be the fuller original rather than a truncated duplicate.
    def file_rank(f):
        name = f["n"] or ""
        reupload = 1 if re.search(r"_\d+$", name) else 0
        return (reupload, -len(name))

    best_per_language: dict[str, dict] = {}
    for f in sorted(files, key=file_rank):
        language = f["l"] or "?"
        if language not in best_per_language and f["p"]:
            best_per_language[language] = f

    unique = sorted(
        best_per_language.values(),
        key=lambda f: LANGUAGE_ORDER.index(f["l"]) if f["l"] in LANGUAGE_ORDER else 9,
    )
    hidden = len(files) - len(unique)

    # The heading names the document; the pills name its languages. A language
    # suffix on the heading ("… Agenda of the Assembly_es") is noise there, and
    # misleading when the group holds several languages.
    label = LANG_SUFFIX.sub("", entry["label"] or entry["files"][0]["n"] or "").strip()

    documents.append({
        "f": folder,
        "t": label,
        "c": entry["code"] or "",
        "d": (entry["date"] or "")[:10],
        "s": entry["source"] or "",
        "v": unique,
        "h": hidden,          # duplicate files collapsed behind the pills
    })

    # Count against the folder and all its ancestors.
    parts = folder.split("/")
    for depth in range(1, len(parts) + 1):
        folder_counts["/".join(parts[:depth])] += 1

def document_order(doc: dict):
    """
    Sort documents the way a person reads a document series.

    Plain text sorting puts ISBA/2/C/10 before ISBA/2/C/3, because "1" precedes
    "3" character by character. Splitting the code into its parts and comparing
    the numbers as numbers gives 1, 2, 3 … 10, 11.

    Sub-types order after the plain series: ISBA/2/C/9 then ISBA/2/C/L.1 then
    ISBA/2/C/CRP.1, which is how ISA lists them.
    """
    code = doc["c"] or ""
    match = re.match(
        r"ISBA/(\d+)/(A|C|LTC|FC)/(?:(L|CRP|INF|WP)\.)?(\d+)"
        r"(?:/(Add|Rev|Corr)\.(\d+))?$", code)
    if not match:
        # Uncoded documents sort last, alphabetically by title.
        return (1, 0, "", 0, 0, doc["t"].lower())

    session, body, subtype, number, revtype, revnum = match.groups()
    # Luca's ordering: CRP, then L., then INF, then the plain series.
    subtype_rank = {"CRP": 0, "L": 1, "INF": 2, "WP": 3, "": 4}.get(subtype or "", 5)
    return (0, int(session), f"{subtype_rank}", int(number),
            int(revnum or 0), doc["t"].lower())


documents.sort(key=lambda d: (d["f"], document_order(d)))

payload = {
    "docs": documents,
    "counts": dict(folder_counts),
    "langs": LANGUAGE_NAMES,
}

total_files = len(rows)
total_docs = len(documents)

OUT.parent.mkdir(exist_ok=True)
OUT.write_text("""<!doctype html>
<html><head><meta charset="utf-8"><title>ISA documents — review</title>
<style>
 :root{color-scheme:light dark;--line:rgba(128,128,128,.22);--soft:rgba(128,128,128,.10)}
 *{box-sizing:border-box}
 body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;
      background:Canvas;color:CanvasText;height:100vh;display:flex;flex-direction:column}
 header{padding:12px 18px;border-bottom:1px solid var(--line);display:flex;
        align-items:center;gap:16px;flex-wrap:wrap}
 h1{font-size:16px;margin:0;font-weight:650;white-space:nowrap}
 .stat{font-size:12px;opacity:.65}
 #q{flex:1 1 320px;min-width:220px;padding:8px 11px;font-size:14px;
    border:1px solid var(--line);border-radius:7px;background:Canvas;color:CanvasText}
 main{flex:1;display:flex;min-height:0}
 nav{width:310px;flex:0 0 310px;overflow-y:auto;border-right:1px solid var(--line);padding:8px 0 40px}
 section{flex:1;overflow-y:auto;padding:6px 18px 60px}
 .node{user-select:none}
 .row{display:flex;align-items:center;gap:6px;padding:5px 12px;cursor:pointer;
      border-radius:6px;font-size:13px}
 .row:hover{background:var(--soft)}
 .row.sel{background:rgba(90,140,220,.20);font-weight:600}
 .tw{width:13px;opacity:.5;font-size:10px;flex:0 0 13px}
 .nm{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
 .ct{opacity:.5;font-size:11px;font-variant-numeric:tabular-nums}
 .kids{margin-left:13px;border-left:1px solid var(--line)}
 .crumb{font-size:12px;opacity:.65;padding:10px 2px 4px}
 .doc{border-bottom:1px solid var(--soft);padding:9px 4px}
 .dt{font-weight:550;margin-bottom:3px}
 .dmeta{font-size:12px;opacity:.6;display:flex;gap:12px;flex-wrap:wrap;margin-bottom:5px}
 .vers{display:flex;gap:6px;flex-wrap:wrap}
 a.v{font-size:12px;padding:3px 9px;border:1px solid var(--line);border-radius:20px;
     text-decoration:none;color:inherit}
 a.v:hover{background:rgba(90,140,220,.22);border-color:rgba(90,140,220,.5)}
 a.v.miss{opacity:.4;pointer-events:none}
 .empty{opacity:.55;padding:24px 2px}
 .more{opacity:.6;font-size:13px;padding:12px 2px}
 /* feedback */
 .note{margin-left:auto;font-size:11px;padding:2px 9px;border:1px solid var(--line);
       border-radius:20px;cursor:pointer;opacity:.6;background:none;color:inherit}
 .note:hover{opacity:1;border-color:rgba(90,140,220,.6)}
 .note.has{opacity:1;border-color:rgba(220,160,60,.8);background:rgba(220,160,60,.16)}
 .notebox{width:100%;margin-top:6px;padding:6px 9px;font:13px inherit;border-radius:6px;
          border:1px solid rgba(90,140,220,.5);background:Canvas;color:CanvasText}
 .fbbar{display:flex;gap:8px;align-items:center;margin-left:auto}
 .fbcount{font-size:12px;opacity:.7}
 button.act{font:13px inherit;padding:6px 12px;border:1px solid var(--line);
            border-radius:7px;cursor:pointer;background:Canvas;color:CanvasText}
 button.act:hover{background:var(--soft)}
 .crumb .note{margin-left:10px}
 .del{font-size:12px;padding:2px 8px;border:1px solid var(--line);border-radius:20px;
      cursor:pointer;opacity:.45;background:none;color:inherit;line-height:1.2}
 .del:hover{opacity:1;border-color:rgba(200,70,70,.7);color:rgb(200,70,70)}
 .del.on{opacity:1;border-color:rgba(200,70,70,.85);background:rgba(200,70,70,.18);
         color:rgb(200,70,70)}
 .doc.dead .dt,.doc.dead .vers{opacity:.4;text-decoration:line-through}
</style></head><body>

<header>
  <h1>ISA documents</h1>
  <span class="stat" id="stat"></span>
  <input id="q" placeholder="Search title, code or filename…  (ISBA/27/C, REMP, Nauru)" autocomplete="off">
  <span class="fbbar">
    <span class="fbcount" id="fbcount"></span>
    <button class="act" id="export">Export feedback</button>
    <button class="act" id="clear">Clear all notes</button>
  </span>
</header>

<main>
  <nav id="tree"></nav>
  <section id="list"></section>
</main>

<script id="data" type="application/json">__PAYLOAD__</script>
<script>
const DATA = JSON.parse(document.getElementById('data').textContent);
const DOCS = DATA.docs, COUNTS = DATA.counts, LANGS = DATA.langs;
const PAGE = 300;

// Feedback lives in the browser's local storage, so notes survive closing the
// page and are not lost when the review is regenerated.
//
// NOTES_VERSION clears everything when it changes. Bumped after the first round
// of feedback was exported and acted on, so the page starts clean rather than
// re-showing notes that are already dealt with.
const NOTES_VERSION = '2026-08-11';
if (localStorage.getItem('isaNotesVersion') !== NOTES_VERSION) {
  localStorage.removeItem('isaNotes');
  localStorage.setItem('isaNotesVersion', NOTES_VERSION);
}
const notes = JSON.parse(localStorage.getItem('isaNotes') || '{}');

document.getElementById('stat').textContent =
  DOCS.length.toLocaleString() + ' documents · ' +
  DOCS.reduce((n,d)=>n+d.v.length,0).toLocaleString() + ' files';

// ---- build folder tree ----------------------------------------------------
const tree = {};
for (const path of Object.keys(COUNTS)) {
  const parts = path.split('/');
  let node = tree;
  for (const part of parts) node = (node[part] ??= {});
}

function numeric(a, b) {
  const na = a.match(/\\d+/), nb = b.match(/\\d+/);
  if (na && nb) return +na[0] - +nb[0];
  return a.localeCompare(b);
}

let selected = 'Sessions';

function renderTree(node, prefix, depth) {
  const names = Object.keys(node).sort((a, b) => {
    const pa = prefix ? prefix + '/' + a : a, pb = prefix ? prefix + '/' + b : b;
    if (depth === 0) return (COUNTS[pb]||0) - (COUNTS[pa]||0);
    return numeric(a, b);
  });

  return names.map(name => {
    const path = prefix ? prefix + '/' + name : name;
    const kids = node[name];
    const hasKids = Object.keys(kids).length > 0;
    const open = selected === path || selected.startsWith(path + '/');
    return `<div class="node">
      <div class="row ${selected===path?'sel':''}" data-path="${path}">
        <span class="tw">${hasKids ? (open?'▾':'▸') : ''}</span>
        <span class="nm">${name}</span>
        <span class="ct">${(COUNTS[path]||0).toLocaleString()}</span>
      </div>
      ${hasKids && open ? `<div class="kids">${renderTree(kids, path, depth+1)}</div>` : ''}
    </div>`;
  }).join('');
}

function drawTree() {
  document.getElementById('tree').innerHTML = renderTree(tree, '', 0);
  document.querySelectorAll('.row').forEach(row => {
    row.onclick = () => { selected = row.dataset.path; drawTree(); drawList(); };
  });
}

// ---- document list --------------------------------------------------------
let shown = PAGE;

function matching() {
  const term = document.getElementById('q').value.trim().toLowerCase();
  return DOCS.filter(d => {
    const inFolder = d.f === selected || d.f.startsWith(selected + '/');
    if (!term) return inFolder;
    const hay = (d.t + ' ' + d.c + ' ' + d.v.map(v=>v.n).join(' ')).toLowerCase();
    return hay.includes(term) && (inFolder || term.length > 2);
  });
}

function drawList() {
  const list = document.getElementById('list');
  const found = matching();
  const slice = found.slice(0, shown);

  if (!found.length) {
    list.innerHTML = `<div class="crumb">${selected}</div>
                      <div class="empty">No documents here.</div>`;
    return;
  }

  const folderNote = notes['folder:' + selected];
  list.innerHTML =
    `<div class="crumb">${selected} — ${found.length.toLocaleString()} documents` +
    `<button class="note ${folderNote ? 'has' : ''}" data-k="folder:${selected}">` +
    `${folderNote ? 'note ✎' : 'note on this folder'}</button></div>` +
    slice.map(d => {
      const versions = d.v.map(v => {
        const name = LANGS[v.l] || (v.l === '?' ? v.x.toUpperCase() : v.l);
        return v.p
          ? `<a class="v" href="${v.p}" target="_blank" title="${v.n}">${name}</a>`
          : `<span class="v miss">${name}</span>`;
      }).join('');
      const meta = [d.d, d.s].filter(Boolean).join(' · ');
      const key = 'doc:' + (d.c || d.t).slice(0, 90);
      const note = notes[key];
      const dead = notes['del:' + (d.c || d.t).slice(0, 90)];
      // "Decision" leads many ISA titles; bolding it makes the decisions
      // scannable in a long list.
      const title = escapeHtml(d.t).replace(/^(Draft [Dd]ecision|[Dd]ecision)\b/, '<b>$1</b>');
      return `<div class="doc ${dead ? 'dead' : ''}">
        <div class="dt">${title}</div>
        <div class="dmeta"><span>${meta}</span><span>${d.v.length} language${d.v.length>1?'s':''}</span>
          <button class="note ${note ? 'has' : ''}" data-k="${key}">${note ? 'note ✎' : 'note'}</button>
          <button class="del ${dead ? 'on' : ''}" data-d="${key}" title="${dead ? 'Keep this document' : 'Mark for removal from the corpus'}">${dead ? 'marked ×' : '×'}</button></div>
        <div class="vers">${versions}</div>
        ${note ? `<div class="dmeta"><em>${escapeHtml(note)}</em></div>` : ''}
      </div>`;
    }).join('') +
    (found.length > shown
      ? `<div class="more"><button id="more">Show more (${(found.length-shown).toLocaleString()} remaining)</button></div>`
      : '');

  const button = document.getElementById('more');
  if (button) button.onclick = () => { shown += PAGE; drawList(); };

  // Mark for removal — toggles, so it is always reversible.
  list.querySelectorAll('.del').forEach(b => {
    b.onclick = () => {
      const key = 'del:' + b.dataset.d.slice(4);
      if (notes[key]) delete notes[key]; else notes[key] = 'remove from corpus';
      localStorage.setItem('isaNotes', JSON.stringify(notes));
      drawList(); updateCount();
    };
  });

  // Notes: click opens an inline box, blur or Enter saves.
  list.querySelectorAll('.note').forEach(b => {
    b.onclick = () => {
      const key = b.dataset.k;
      if (b.parentElement.querySelector('.notebox')) return;
      const box = document.createElement('input');
      box.className = 'notebox';
      box.placeholder = 'e.g. put this in Sessions/Session-4/Council — wrong folder';
      box.value = notes[key] || '';
      const save = () => {
        const v = box.value.trim();
        if (v) notes[key] = v; else delete notes[key];
        localStorage.setItem('isaNotes', JSON.stringify(notes));
        drawList(); updateCount();
      };
      box.onblur = save;
      box.onkeydown = e => { if (e.key === 'Enter') box.blur(); if (e.key === 'Escape') drawList(); };
      b.parentElement.insertAdjacentElement('afterend', box);
      box.focus();
    };
  });
}

function updateCount() {
  const n = Object.keys(notes).length;
  document.getElementById('fbcount').textContent = n ? `${n} note${n>1?'s':''}` : '';
}

document.getElementById('clear').onclick = () => {
  const n = Object.keys(notes).length;
  if (!n) { alert('There are no notes to clear.'); return; }
  // Confirm, because there is no undo and the notes are not stored anywhere else.
  if (!confirm(`Delete all ${n} note${n>1?'s':''} and removal marks?\\n\\nThis cannot be undone. Export first if you want to keep them.`)) return;
  for (const k of Object.keys(notes)) delete notes[k];
  localStorage.removeItem('isaNotes');
  drawList(); updateCount();
};

document.getElementById('export').onclick = () => {
  const entries = Object.entries(notes);
  if (!entries.length) { alert('No notes yet. Click "note" on a document or folder.'); return; }
  const lines = ['ISA classification feedback', new Date().toISOString().slice(0,10), ''];
  const label = {folder: 'FOLDER', doc: 'DOCUMENT', del: 'REMOVE'};
  for (const [k, v] of entries.sort()) {
    const [kind, ...rest] = k.split(':');
    lines.push(`${label[kind] || kind.toUpperCase()}: ${rest.join(':')}`);
    if (kind !== 'del') lines.push(`  ${v}`);
    lines.push('');
  }
  const blob = new Blob([lines.join('\\n')], {type: 'text/plain'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'isa-feedback.txt';
  a.click();
};

function escapeHtml(s) {
  return (s||'').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

let timer;
document.getElementById('q').addEventListener('input', () => {
  clearTimeout(timer);
  timer = setTimeout(() => { shown = PAGE; drawList(); }, 160);
});

drawTree();
drawList();
updateCount();
</script>
</body></html>""".replace("__PAYLOAD__", json.dumps(payload, separators=(",", ":"))),
    encoding="utf-8")

print(f"Wrote {OUT}")
print(f"  {total_docs:,} documents  ({total_files:,} files, language versions grouped)")
print(f"  page size: {OUT.stat().st_size/1e6:.1f} MB")

sessions = sum(1 for d in documents if d["f"].startswith("Sessions/"))
print(f"  Sessions: {sessions:,} documents")
connection.close()
