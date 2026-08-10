"""
Generate a browsable HTML review of the whole corpus, for spot-checking.

Renders the folder structure as a nested, expandable tree — Sessions ->
Session-27 -> Council -> the documents themselves — with every document listed
under its folder. A search box filters by title, code or filename across the
whole corpus.

An earlier version presented a flat list of 300 sections with a non-clickable
summary of sessions at the top, which made drilling into a session impossible.

Usage: python scripts/generate_review.py
Output: data/classification-review.html
"""

import html
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
OUT = ROOT / "data" / "classification-review.html"

connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
connection.row_factory = sqlite3.Row

esc = html.escape

documents = connection.execute("""
    SELECT folder, display_label, title, language, canonical_code,
           publication_date, identity_source, ext
    FROM classified
    ORDER BY folder, canonical_code, display_label
""").fetchall()

total = len(documents)

# ---------------------------------------------------------------------------
# Build a nested tree from the folder paths
# ---------------------------------------------------------------------------

def new_node():
    return {"children": defaultdict(new_node), "docs": [], "count": 0}


tree = new_node()

for row in documents:
    parts = (row["folder"] or "Other").split("/")
    node = tree
    node["count"] += 1
    for part in parts:
        node = node["children"][part]
        node["count"] += 1
    node["docs"].append(row)


def sort_key(name: str):
    """Session-9 should sit before Session-10, not after."""
    match = re.search(r"(\d+)", name)
    return (0, int(match.group(1))) if match else (1, name.lower())


def render(node, name: str, depth: int, path: str) -> str:
    children = node["children"]
    docs = node["docs"]
    open_attr = " open" if depth == 0 else ""

    rows = []
    for row in docs:
        label = row["display_label"] or row["title"]
        meta = " · ".join(filter(None, [
            row["language"] or None,
            (row["publication_date"] or "")[:10] or None,
            row["ext"],
        ]))
        rows.append(
            f'<div class="doc" data-s="{esc((label + " " + (row["title"] or "")).lower())}">'
            f'<span class="dl">{esc(label[:150])}</span>'
            f'<span class="dm">{esc(meta)}</span>'
            f'<span class="df">{esc(row["title"][:60])}</span>'
            f"</div>"
        )

    inner = "".join(
        render(children[key], key, depth + 1, f"{path}/{key}")
        for key in sorted(children, key=sort_key)
    )

    return (
        f'<details class="n d{min(depth,3)}"{open_attr} data-path="{esc(path.lower())}">'
        f'<summary><span class="nm">{esc(name)}</span>'
        f'<span class="ct">{node["count"]:,}</span></summary>'
        f'<div class="body">{inner}{"".join(rows)}</div>'
        f"</details>"
    )


folder_tree = "".join(
    render(tree["children"][key], key, 0, key)
    for key in sorted(tree["children"], key=lambda k: -tree["children"][k]["count"])
)

# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------

collections = defaultdict(list)
for row in connection.execute("""
    SELECT dc.collection, c.display_label, c.folder, c.language
    FROM document_collections dc JOIN classified c ON c.row_key = dc.row_key
    ORDER BY dc.collection, c.display_label
"""):
    collections[row["collection"]].append(row)

collection_html = []
for name, items in sorted(collections.items(), key=lambda kv: -len(kv[1])):
    rows = "".join(
        f'<div class="doc" data-s="{esc((r["display_label"] or "").lower())}">'
        f'<span class="dl">{esc((r["display_label"] or "")[:150])}</span>'
        f'<span class="dm">{esc(r["language"] or "")}</span>'
        f'<span class="df">{esc(r["folder"][:52])}</span></div>'
        for r in items[:400]
    )
    more = (f'<div class="doc muted">… and {len(items)-400:,} more</div>'
            if len(items) > 400 else "")
    collection_html.append(
        f'<details class="n d0" data-path="{esc(name.lower())}">'
        f'<summary><span class="nm">{esc(name)}</span>'
        f'<span class="ct">{len(items):,}</span></summary>'
        f'<div class="body">{rows}{more}</div></details>'
    )

# ---------------------------------------------------------------------------

stats = connection.execute("""
    SELECT
      SUM(canonical_code IS NOT NULL AND human_title IS NOT NULL AND human_title != '') AS both,
      SUM(canonical_code IS NULL AND (human_title IS NULL OR human_title = '')) AS neither,
      SUM(publication_date IS NOT NULL) AS dated
    FROM classified
""").fetchone()

OUT.parent.mkdir(exist_ok=True)
OUT.write_text(f"""<!doctype html>
<html><head><meta charset="utf-8"><title>ISA classification review</title>
<style>
 :root {{ color-scheme: light dark; }}
 * {{ box-sizing: border-box; }}
 body {{ font: 14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif; margin: 0;
        padding: 20px 24px 60px; background: Canvas; color: CanvasText; }}
 h1 {{ font-size: 19px; margin: 0 0 3px; }}
 .sub {{ opacity: .7; margin-bottom: 14px; font-size: 13px; }}
 .bar {{ position: sticky; top: 0; background: Canvas; padding: 10px 0 12px;
         border-bottom: 1px solid rgba(128,128,128,.25); margin-bottom: 12px; z-index: 5; }}
 #q {{ width: 100%; max-width: 520px; padding: 9px 11px; font-size: 14px;
       border: 1px solid rgba(128,128,128,.45); border-radius: 6px;
       background: Canvas; color: CanvasText; }}
 .tabs {{ display: inline-flex; gap: 4px; margin-left: 12px; vertical-align: middle; }}
 .tab {{ padding: 7px 14px; border: 1px solid rgba(128,128,128,.35); border-radius: 6px;
         cursor: pointer; font-size: 13px; }}
 .tab.on {{ background: rgba(128,128,128,.18); font-weight: 600; }}
 .hint {{ font-size: 12px; opacity: .6; margin-top: 8px; }}
 details.n {{ border-left: 2px solid rgba(128,128,128,.22); margin: 2px 0 2px 0; }}
 details.n > summary {{ cursor: pointer; padding: 5px 10px; display: flex;
        justify-content: space-between; gap: 12px; list-style: none; }}
 details.n > summary:hover {{ background: rgba(128,128,128,.10); }}
 summary::-webkit-details-marker {{ display: none; }}
 summary::before {{ content: "▸"; margin-right: 7px; opacity: .55; font-size: 11px; }}
 details[open] > summary::before {{ content: "▾"; }}
 .nm {{ font-weight: 600; }}
 .d1 > summary .nm, .d2 > summary .nm {{ font-weight: 500; }}
 .ct {{ opacity: .55; font-variant-numeric: tabular-nums; font-size: 12px; }}
 .body {{ padding-left: 16px; }}
 .doc {{ display: flex; gap: 12px; padding: 3px 10px; font-size: 13px;
         border-top: 1px solid rgba(128,128,128,.10); }}
 .doc:hover {{ background: rgba(128,128,128,.08); }}
 .dl {{ flex: 1 1 auto; min-width: 0; }}
 .dm {{ flex: 0 0 130px; opacity: .6; font-size: 12px; }}
 .df {{ flex: 0 0 300px; opacity: .45; font-size: 11px; overflow: hidden;
        white-space: nowrap; text-overflow: ellipsis; }}
 .muted {{ opacity: .6; font-style: italic; }}
 .hide {{ display: none !important; }}
 @media (max-width: 900px) {{ .df {{ display: none; }} }}
</style></head><body>

<h1>ISA document classification — review</h1>
<div class="sub">
  {total:,} files · {stats['both']:,} with code + title ·
  {stats['neither']:,} still filename-only · {stats['dated']:,} with a publication date
</div>

<div class="bar">
  <input id="q" placeholder="Search titles, codes, filenames…  (e.g. ISBA/27/C, REMP, Nauru)" autocomplete="off">
  <span class="tabs">
    <span class="tab on" data-view="folders">Folders</span>
    <span class="tab" data-view="collections">Collections</span>
  </span>
  <div class="hint">Click a folder to open it. Sessions &rsaquo; Session-27 &rsaquo; Council &rsaquo; documents.</div>
</div>

<div id="folders">{folder_tree}</div>
<div id="collections" class="hide">{"".join(collection_html)}</div>

<script>
 const q = document.getElementById('q');
 const views = {{ folders: document.getElementById('folders'),
                 collections: document.getElementById('collections') }};

 document.querySelectorAll('.tab').forEach(tab => {{
   tab.onclick = () => {{
     document.querySelectorAll('.tab').forEach(t => t.classList.remove('on'));
     tab.classList.add('on');
     for (const [name, el] of Object.entries(views))
       el.classList.toggle('hide', name !== tab.dataset.view);
   }};
 }});

 let timer;
 q.addEventListener('input', () => {{
   clearTimeout(timer);
   timer = setTimeout(() => run(q.value.trim().toLowerCase()), 180);
 }});

 function run(term) {{
   const active = document.querySelector('.tab.on').dataset.view;
   const root = views[active];

   if (!term) {{
     root.querySelectorAll('.doc, details.n').forEach(el => el.classList.remove('hide'));
     root.querySelectorAll('details.n').forEach((d, i) => d.open = d.classList.contains('d0') && i < 1);
     return;
   }}

   root.querySelectorAll('.doc').forEach(doc => {{
     doc.classList.toggle('hide', !doc.dataset.s.includes(term));
   }});

   // Show a folder if it has a visible document, or its own path matches.
   const nodes = [...root.querySelectorAll('details.n')].reverse();
   nodes.forEach(node => {{
     const hasDoc = node.querySelector('.doc:not(.hide)');
     const hasNode = node.querySelector('details.n:not(.hide)');
     const pathHit = node.dataset.path.includes(term);
     const show = hasDoc || hasNode || pathHit;
     node.classList.toggle('hide', !show);
     node.open = !!show;
   }});
 }}
</script>
</body></html>""", encoding="utf-8")

print(f"Wrote {OUT}")
print(f"  {total:,} documents in a browsable tree")
print(f"  {len(collections)} collections")
print(f"  page size: {OUT.stat().st_size/1e6:.1f} MB")
connection.close()
