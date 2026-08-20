"""
Generate a browsable review of the PROPOSED folder tree, before anything moves.

Same two-pane browser as generate_review.py, reading from `folder_proposal`
instead of `classified.folder`. Two things added because this is a proposal, not
the live structure:

  - a MOVED badge on any document whose folder would change, with the old
    folder shown so a move can be judged rather than taken on faith
  - the evidence tag (`why`) behind each placement — session-page, relationship,
    subject, own-comments, and so on — so a wrong placement can be traced back
    to the rule that produced it

Nothing in the database changes from running this. It only reads.

Usage: python scripts/generate_proposal_review.py
Output: data/folder-proposal-review.html
"""

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
OUT = ROOT / "data" / "folder-proposal-review.html"

LANGUAGE_NAMES = {
    "en": "English", "fr": "French", "es": "Spanish",
    "ru": "Russian", "ar": "Arabic", "ch": "Chinese",
}
LANGUAGE_ORDER = ["en", "fr", "es", "ru", "ar", "ch"]

WHY_LABELS = {
    "session-page": "ISA session page",
    "own-comments": "has its own comments",
    "own-comments-by-code": "has its own comments (by code)",
    "relationship": "comments on / amends another document",
    "relationship-by-code": "comments on (session inferred from code)",
    "relationship-draft-reg": "comments on a draft regulation",
    "relationship-orphan": "comments on an uncoded document",
    "subject": "matched by subject",
    "subject+submitter": "matched by subject and submitter",
    "official-by-session": "official document, session inferred",
    "official-undated": "official document, no session found",
    "kind": "matched by document kind",
    "numbered": "ISA's numbered Technical Study series",
    "dr-topic-rescued": "draft-regulation working topic",
    "subject-rescued": "matched by subject (second pass)",
    "scientific-content": "scientific/technical content",
    "unmatched": "no rule matched — needs a look",
    "none": "no evidence — Unsorted",
}

connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
connection.row_factory = sqlite3.Row

rows = connection.execute("""
    SELECT c.folder AS old_folder, fp.folder AS new_folder, fp.why,
           c.document_group, c.display_label, c.title, c.canonical_code,
           c.language, c.publication_date, c.ext, c.identity_source,
           b.local_path, d.sha256
    FROM folder_proposal fp
    JOIN classified c ON c.row_key = fp.row_key
    LEFT JOIN downloads d ON d.row_key = c.row_key
    LEFT JOIN blobs b     ON b.sha256  = d.sha256
    WHERE fp.folder != '_Excluded'
""").fetchall()

# A byte-identical file can carry a code on one row and none on another - the
# same re-upload pattern build_folders.py already resolves for FOLDER
# placement (ISBA/1/A/1's two uploads), but this page's document-card grouping
# used a different, older key that never learned about it. Three rows of one
# credentials document - two coded ISBA/3/A/8, one not - landed in the right
# folder together but still showed as separate cards, because the uncoded
# rows fell back to document_group/title instead of the code their identical
# sibling carries. Resolve the code per sha256 BEFORE grouping, the same
# direction of fix, applied here to display rather than to folders.
code_by_sha: dict[str, str] = {}
for row in rows:
    if row["sha256"] and row["canonical_code"] and row["sha256"] not in code_by_sha:
        code_by_sha[row["sha256"]] = row["canonical_code"]

# --- collapse files into documents, grouped by the NEW folder ---------------
groups: dict[tuple[str, str], dict] = {}
for row in rows:
    resolved_code = row["canonical_code"] or code_by_sha.get(row["sha256"])
    key = (row["new_folder"], resolved_code or row["document_group"] or row["title"])
    entry = groups.setdefault(key, {
        "folder": row["new_folder"],
        "old_folder": row["old_folder"],
        "why": row["why"],
        "code": row["canonical_code"],
        "label": row["display_label"],
        "label_lang": row["language"],
        "date": row["publication_date"],
        "source": row["identity_source"],
        "files": [],
    })
    if row["canonical_code"] and not entry["code"]:
        entry["code"] = row["canonical_code"]
        entry["label"] = row["display_label"]
        entry["label_lang"] = row["language"]
    if row["language"] == "en" and entry["label_lang"] != "en" and row["display_label"]:
        entry["label"] = row["display_label"]
        entry["label_lang"] = "en"
    if row["publication_date"] and not entry["date"]:
        entry["date"] = row["publication_date"]

    path = (row["local_path"] or "").replace("\\", "/")
    if path.startswith("data/"):
        path = path[len("data/"):]
    entry["files"].append({"l": row["language"] or "?", "p": path,
                           "n": row["title"], "x": row["ext"]})

documents = []
folder_counts: dict[str, int] = defaultdict(int)
LANG_SUFFIX = re.compile(r"_(en|fr|es|ru|ar|ch)\s*$", re.IGNORECASE)

for (folder, _), entry in groups.items():
    files = entry["files"]

    def file_rank(f):
        name = f["n"] or ""
        reupload = 1 if re.search(r"_\d+$", name) else 0
        return (reupload, -len(name))

    best_per_language: dict[str, dict] = {}
    for f in sorted(files, key=file_rank):
        language = f["l"] or "?"
        if language not in best_per_language and f["p"]:
            best_per_language[language] = f

    unique = sorted(best_per_language.values(),
                    key=lambda f: LANGUAGE_ORDER.index(f["l"]) if f["l"] in LANGUAGE_ORDER else 9)
    hidden = len(files) - len(unique)
    label = LANG_SUFFIX.sub("", entry["label"] or entry["files"][0]["n"] or "").strip()

    moved = entry["old_folder"] != folder

    documents.append({
        "f": folder, "of": entry["old_folder"], "mv": moved,
        "w": entry["why"] or "", "t": label, "c": entry["code"] or "",
        "d": (entry["date"] or "")[:10], "s": entry["source"] or "",
        "v": unique, "h": hidden,
    })

    parts = folder.split("/")
    for depth in range(1, len(parts) + 1):
        folder_counts["/".join(parts[:depth])] += 1


def document_order(doc: dict):
    code = doc["c"] or ""
    match = re.match(
        r"ISBA/(\d+)/(A|C|LTC|FC)/(?:(L|CRP|INF|WP)\.)?(\d+)"
        r"(?:/(Add|Rev|Corr)\.(\d+))?$", code)
    if not match:
        return (1, 0, "", 0, 0, doc["t"].lower())
    session, body, subtype, number, revtype, revnum = match.groups()
    subtype_rank = {"CRP": 0, "L": 1, "INF": 2, "WP": 3, "": 4}.get(subtype or "", 5)
    return (0, int(session), f"{subtype_rank}", int(number), int(revnum or 0), doc["t"].lower())


documents.sort(key=lambda d: (d["f"], document_order(d)))

payload = {
    "docs": documents,
    "counts": dict(folder_counts),
    "langs": LANGUAGE_NAMES,
    "why": WHY_LABELS,
}

total_files = len(rows)
total_docs = len(documents)
total_moved = sum(1 for d in documents for _ in d["v"] if d["mv"])

OUT.parent.mkdir(exist_ok=True)
OUT.write_text("""<!doctype html>
<html><head><meta charset="utf-8"><title>ISA folder proposal — review</title>
<style>
 :root{color-scheme:light dark;--line:rgba(128,128,128,.22);--soft:rgba(128,128,128,.10)}
 *{box-sizing:border-box}
 body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;
      background:Canvas;color:CanvasText;height:100vh;display:flex;flex-direction:column}
 header{padding:12px 18px;border-bottom:1px solid var(--line);display:flex;
        align-items:center;gap:16px;flex-wrap:wrap}
 h1{font-size:16px;margin:0;font-weight:650;white-space:nowrap}
 .stat{font-size:12px;opacity:.65}
 #q{flex:1 1 280px;min-width:200px;padding:8px 11px;font-size:14px;
    border:1px solid var(--line);border-radius:7px;background:Canvas;color:CanvasText}
 #onlyMoved{font-size:12px;display:flex;align-items:center;gap:5px;opacity:.8;white-space:nowrap}
 main{flex:1;display:flex;min-height:0}
 nav{width:320px;flex:0 0 320px;overflow-y:auto;border-right:1px solid var(--line);padding:8px 0 40px}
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
 .dmeta{font-size:12px;opacity:.6;display:flex;gap:12px;flex-wrap:wrap;margin-bottom:5px;align-items:center}
 .vers{display:flex;gap:6px;flex-wrap:wrap}
 a.v{font-size:12px;padding:3px 9px;border:1px solid var(--line);border-radius:20px;
     text-decoration:none;color:inherit}
 a.v:hover{background:rgba(90,140,220,.22);border-color:rgba(90,140,220,.5)}
 a.v.miss{opacity:.4;pointer-events:none}
 .empty{opacity:.55;padding:24px 2px}
 .more{opacity:.6;font-size:13px;padding:12px 2px}
 .moved{font-size:11px;padding:2px 8px;border-radius:20px;background:rgba(220,160,60,.18);
        border:1px solid rgba(220,160,60,.6);white-space:nowrap}
 .oldpath{opacity:.65;font-family:ui-monospace,monospace;font-size:11px}
 .why{font-size:11px;padding:2px 8px;border-radius:20px;background:rgba(90,140,220,.14);
      border:1px solid rgba(90,140,220,.4);white-space:nowrap}
 .why.unsure{background:rgba(200,70,70,.14);border-color:rgba(200,70,70,.5)}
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
</style></head><body>

<header>
  <h1>ISA folder proposal</h1>
  <span class="stat" id="stat"></span>
  <label id="onlyMoved"><input type="checkbox" id="movedOnly"> moved only</label>
  <input id="q" placeholder="Search title, code or filename…" autocomplete="off">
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
const DOCS = DATA.docs, COUNTS = DATA.counts, LANGS = DATA.langs, WHY = DATA.why;
const PAGE = 300;

const NOTES_VERSION = 'proposal-2026-08-14';
if (localStorage.getItem('isaProposalNotesVersion') !== NOTES_VERSION) {
  localStorage.removeItem('isaProposalNotes');
  localStorage.setItem('isaProposalNotesVersion', NOTES_VERSION);
}
const notes = JSON.parse(localStorage.getItem('isaProposalNotes') || '{}');

const movedCount = DOCS.filter(d => d.mv).length;
document.getElementById('stat').textContent =
  DOCS.length.toLocaleString() + ' documents · ' +
  DOCS.reduce((n,d)=>n+d.v.length,0).toLocaleString() + ' files · ' +
  movedCount.toLocaleString() + ' moved';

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

let shown = PAGE;

function matching() {
  const term = document.getElementById('q').value.trim().toLowerCase();
  const movedOnly = document.getElementById('movedOnly').checked;
  return DOCS.filter(d => {
    const inFolder = d.f === selected || d.f.startsWith(selected + '/');
    if (movedOnly && !d.mv) return false;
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
    list.innerHTML = `<div class="crumb">${selected}</div><div class="empty">No documents here.</div>`;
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
      const whyLabel = WHY[d.w] || d.w;
      const unsure = d.w === 'unmatched' || d.w === 'none';
      // Bold "Decision" - but titles here read "ISBA/3/A/8 – Decision of
      // the Assembly...", code first, so anchoring to the very start of the
      // string (as the plain review page does) never matched. Match at the
      // start OR right after the code/label separator instead.
      const title = escapeHtml(d.t).replace(/(^|\\u2013\\s*)(Draft [Dd]ecision|[Dd]ecision)\\b/, '$1<b>$2</b>');
      return `<div class="doc">
        <div class="dt">${title}</div>
        <div class="dmeta">
          <span>${meta}</span><span>${d.v.length} language${d.v.length>1?'s':''}</span>
          <span class="why ${unsure?'unsure':''}">${escapeHtml(whyLabel)}</span>
          ${d.mv ? `<span class="moved">moved</span><span class="oldpath">was: ${escapeHtml(d.of)}</span>` : ''}
          <button class="note ${note ? 'has' : ''}" data-k="${key}">${note ? 'note ✎' : 'note'}</button>
        </div>
        <div class="vers">${versions}</div>
        ${note ? `<div class="dmeta"><em>${escapeHtml(note)}</em></div>` : ''}
      </div>`;
    }).join('') +
    (found.length > shown
      ? `<div class="more"><button id="more">Show more (${(found.length-shown).toLocaleString()} remaining)</button></div>`
      : '');

  const button = document.getElementById('more');
  if (button) button.onclick = () => { shown += PAGE; drawList(); };

  list.querySelectorAll('.note').forEach(b => {
    b.onclick = () => {
      const key = b.dataset.k;
      if (b.parentElement.querySelector('.notebox')) return;
      const box = document.createElement('input');
      box.className = 'notebox';
      box.placeholder = 'e.g. this belongs in Legal-and-Governing-Texts, not here';
      box.value = notes[key] || '';
      const save = () => {
        const v = box.value.trim();
        if (v) notes[key] = v; else delete notes[key];
        localStorage.setItem('isaProposalNotes', JSON.stringify(notes));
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
  if (!confirm(`Delete all ${n} note${n>1?'s':''}?\\n\\nThis cannot be undone.`)) return;
  for (const k of Object.keys(notes)) delete notes[k];
  localStorage.removeItem('isaProposalNotes');
  drawList(); updateCount();
};

document.getElementById('export').onclick = () => {
  const entries = Object.entries(notes);
  if (!entries.length) { alert('No notes yet. Click "note" on a document or folder.'); return; }
  const lines = ['ISA folder-proposal feedback', new Date().toISOString().slice(0,10), ''];
  const label = {folder: 'FOLDER', doc: 'DOCUMENT'};
  for (const [k, v] of entries.sort()) {
    const [kind, ...rest] = k.split(':');
    lines.push(`${label[kind] || kind.toUpperCase()}: ${rest.join(':')}`);
    lines.push(`  ${v}`);
    lines.push('');
  }
  const blob = new Blob([lines.join('\\n')], {type: 'text/plain'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'isa-folder-proposal-feedback.txt';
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
document.getElementById('movedOnly').addEventListener('change', () => { shown = PAGE; drawList(); });

drawTree();
drawList();
updateCount();
</script>
</body></html>""".replace("__PAYLOAD__", json.dumps(payload, separators=(",", ":"))),
    encoding="utf-8")

print(f"Wrote {OUT}")
print(f"  {total_docs:,} documents  ({total_files:,} files)")
print(f"  page size: {OUT.stat().st_size/1e6:.1f} MB")
connection.close()
