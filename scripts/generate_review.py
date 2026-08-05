"""
Generate a browsable HTML review of the classification, for approval before
anything is uploaded to R2.

Shows every folder and collection with real document titles, so the structure
can be judged on actual content rather than counts alone.

Usage: python scripts/generate_review.py
Output: data/classification-review.html
"""

import html
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
OUT = ROOT / "data" / "classification-review.html"

connection = sqlite3.connect(DB)
connection.row_factory = sqlite3.Row

total = connection.execute("SELECT COUNT(*) FROM classified").fetchone()[0]

# --- folders ---------------------------------------------------------------
folders = defaultdict(list)
for row in connection.execute("""
    SELECT folder, display_label, language, identity_source, ext
    FROM classified ORDER BY folder, display_label
"""):
    folders[row["folder"]].append(dict(row))

# --- collections -----------------------------------------------------------
collections = defaultdict(list)
for row in connection.execute("""
    SELECT dc.collection, c.display_label, c.folder, c.language
    FROM document_collections dc JOIN classified c ON c.row_key = dc.row_key
    ORDER BY dc.collection, c.display_label
"""):
    collections[row["collection"]].append(dict(row))

# --- Other/ clusters -------------------------------------------------------
other_titles = [r[0] for r in connection.execute(
    "SELECT title FROM classified WHERE folder = 'Other'")]
clusters = Counter()
for title in other_titles:
    import re
    clusters[re.split(r"[-_\s.()]+", title.strip())[0].lower()] = clusters.get(
        re.split(r"[-_\s.()]+", title.strip())[0].lower(), 0) + 1

cluster_examples = defaultdict(list)
for title in other_titles:
    import re
    key = re.split(r"[-_\s.()]+", title.strip())[0].lower()
    if len(cluster_examples[key]) < 6:
        cluster_examples[key].append(title)

# --- session summary -------------------------------------------------------
sessions = connection.execute("""
    SELECT session, body, COUNT(*) AS n FROM classified
    WHERE session IS NOT NULL GROUP BY session, body ORDER BY session, body
""").fetchall()
session_map = defaultdict(dict)
for row in sessions:
    session_map[row["session"]][row["body"] or "General"] = row["n"]

esc = html.escape

def doc_rows(items, limit=40):
    out = []
    for item in items[:limit]:
        lang = item.get("language") or "—"
        extra = item.get("folder") or item.get("identity_source") or ""
        out.append(
            f'<tr><td class="lbl">{esc(str(item["display_label"])[:110])}</td>'
            f'<td class="lang">{esc(lang)}</td>'
            f'<td class="src">{esc(str(extra))}</td></tr>'
        )
    if len(items) > limit:
        out.append(f'<tr><td colspan="3" class="more">… and {len(items)-limit:,} more</td></tr>')
    return "".join(out)

sections = []

# Sessions overview
rows = []
for session in sorted(session_map):
    bodies = session_map[session]
    cells = " ".join(f'<span class="pill">{esc(b)} {n}</span>'
                     for b, n in sorted(bodies.items()))
    rows.append(f'<tr><td class="lbl">Session {session}</td><td colspan="2">{cells}</td></tr>')
sections.append(("Session hierarchy",
                 f"{sum(sum(b.values()) for b in session_map.values()):,} documents",
                 "".join(rows)))

# Collections
for name, items in sorted(collections.items(), key=lambda kv: -len(kv[1])):
    sections.append((f"Collection: {name}", f"{len(items):,} documents", doc_rows(items)))

# Folders (non-session first, then session)
top_level = {k: v for k, v in folders.items() if not k.startswith("Session-")}
for name, items in sorted(top_level.items(), key=lambda kv: -len(kv[1])):
    if name == "Other":
        continue
    sections.append((f"Folder: {name}", f"{len(items):,} documents", doc_rows(items)))

# Other/ clusters
other_rows = []
for token, count in sorted(clusters.items(), key=lambda kv: -kv[1]):
    if count < 4:
        continue
    examples = "<br>".join(esc(e[:80]) for e in cluster_examples[token])
    other_rows.append(
        f'<tr><td class="lbl"><b>{esc(token)}</b> ({count})</td>'
        f'<td colspan="2" class="ex">{examples}</td></tr>'
    )
sections.append((f"Other / needs triage", f"{len(other_titles):,} documents",
                 "".join(other_rows)))

body_html = []
for index, (title, subtitle, rows_html) in enumerate(sections):
    body_html.append(f"""
    <details class="sec" {"open" if index == 0 else ""}>
      <summary><span class="t">{esc(title)}</span><span class="n">{esc(subtitle)}</span></summary>
      <table>{rows_html}</table>
    </details>""")

OUT.parent.mkdir(exist_ok=True)
OUT.write_text(f"""<!doctype html>
<html><head><meta charset="utf-8"><title>ISA classification review</title>
<style>
 :root {{ color-scheme: light dark; }}
 body {{ font: 14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif; margin: 0; padding: 24px;
        background: Canvas; color: CanvasText; }}
 h1 {{ font-size: 20px; margin: 0 0 4px; }}
 .sub {{ opacity: .7; margin-bottom: 18px; }}
 #q {{ width: 100%; max-width: 460px; padding: 8px 10px; font-size: 14px;
       border: 1px solid rgba(128,128,128,.4); border-radius: 6px; margin-bottom: 18px;
       background: Canvas; color: CanvasText; }}
 .sec {{ border: 1px solid rgba(128,128,128,.28); border-radius: 8px; margin-bottom: 8px; }}
 summary {{ cursor: pointer; padding: 10px 14px; display: flex; justify-content: space-between;
            gap: 12px; font-weight: 600; }}
 summary::-webkit-details-marker {{ display: none; }}
 .n {{ font-weight: 400; opacity: .65; white-space: nowrap; }}
 table {{ width: 100%; border-collapse: collapse; }}
 td {{ padding: 5px 14px; border-top: 1px solid rgba(128,128,128,.16);
       vertical-align: top; }}
 .lbl {{ width: 62%; }}
 .lang {{ width: 8%; opacity: .7; }}
 .src {{ width: 30%; opacity: .6; font-size: 12px; }}
 .more, .ex {{ opacity: .65; font-size: 12px; }}
 .pill {{ display: inline-block; padding: 1px 8px; margin: 2px;
          border: 1px solid rgba(128,128,128,.35); border-radius: 10px; font-size: 12px; }}
 .hide {{ display: none; }}
</style></head><body>
<h1>ISA document classification — review before upload</h1>
<div class="sub">{total:,} documents classified. Nothing has been uploaded yet.</div>
<input id="q" placeholder="Filter sections… (e.g. Mining, REMP, Session)" autocomplete="off">
{"".join(body_html)}
<script>
 const q = document.getElementById('q');
 q.addEventListener('input', () => {{
   const v = q.value.toLowerCase();
   document.querySelectorAll('.sec').forEach(s => {{
     const t = s.querySelector('.t').textContent.toLowerCase();
     s.classList.toggle('hide', v && !t.includes(v));
   }});
 }});
</script>
</body></html>""", encoding="utf-8")

print(f"Wrote {OUT}")
print(f"  {total:,} documents")
print(f"  {len(folders)} folders, {len(collections)} collections")
connection.close()
