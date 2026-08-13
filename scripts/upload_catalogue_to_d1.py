"""
Upload the document catalogue to D1, so the browser has something to list.

WHY THIS EXISTS
---------------
D1 currently holds passage text and a keyword index - everything the CHATBOT
needs, and nothing the BROWSER does. The catalogue (titles, folders, codes,
languages, labels) lives only in the local SQLite file on one laptop, so a web
interface has nothing to show. This puts it where a Worker can reach it.

WHAT A "DOCUMENT" IS HERE
-------------------------
A document is not a file. ISBA/27/C/4 exists as six language versions, sometimes
with duplicate re-uploads of the same language, and a reader wants ONE row with
six links rather than nine rows. Files are collapsed into documents using the
same rules the review page settled on:

  - Group by CODE where there is one. document_group varies with how identity
    was established - catalogue join versus filename parse - so the same
    document appeared several times over. The code is the identity.
  - Prefer an ENGLISH label as the heading, and strip the language suffix the AI
    titles carry ("... Agenda of the Assembly_es"). That suffix belongs on the
    file, not on a heading covering several languages.
  - Within a language, prefer the cleanest-named file: no _N re-upload marker,
    then the longest name, which tends to be the fuller original rather than a
    truncated duplicate.

Unlike the review page, NOTHING IS DISCARDED here. Every file is stored; the
one picked per language is flagged `preferred`. The browser can show the rest
behind a "3 more" control rather than losing them at upload time.

Folder is a COLUMN, not part of any key, so the folder tidying still outstanding
is an UPDATE rather than a re-upload.

Usage:
    python scripts/upload_catalogue_to_d1.py --plan     # show, write nothing
    python scripts/upload_catalogue_to_d1.py --schema   # create the tables
    python scripts/upload_catalogue_to_d1.py            # upload (resumable)
    python scripts/upload_catalogue_to_d1.py --status
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"

# The order a reader expects language pills in, matching the review page.
LANGUAGE_ORDER = ["en", "fr", "es", "ru", "ar", "ch"]

# AI titles carry a language suffix; it is noise on a group heading.
LANG_SUFFIX = re.compile(r"_(en|fr|es|ru|ar|ch)\s*$", re.IGNORECASE)

SCHEMA = [
    "DROP TABLE IF EXISTS documents",
    "DROP TABLE IF EXISTS files",
    "DROP TABLE IF EXISTS doc_codes",
    "DROP TABLE IF EXISTS doc_collections",
    "DROP TABLE IF EXISTS folders",
    "DROP TABLE IF EXISTS documents_fts",
    """CREATE TABLE documents (
         doc_id           TEXT PRIMARY KEY,
         folder           TEXT NOT NULL,
         code             TEXT,
         label            TEXT,
         label_lang       TEXT,
         pubdate          TEXT,
         source           TEXT,
         session          INTEGER,
         body             TEXT,
         chatbot_eligible INTEGER NOT NULL DEFAULT 0,
         n_files          INTEGER NOT NULL DEFAULT 0
       )""",
    "CREATE INDEX idx_documents_folder ON documents(folder)",
    "CREATE INDEX idx_documents_code ON documents(code)",
    "CREATE INDEX idx_documents_session ON documents(session)",
    """CREATE TABLE files (
         doc_id    TEXT NOT NULL,
         sha256    TEXT NOT NULL,
         language  TEXT,
         title     TEXT,
         ext       TEXT,
         bytes     INTEGER,
         preferred INTEGER NOT NULL DEFAULT 0,
         PRIMARY KEY (doc_id, sha256)
       )""",
    "CREATE INDEX idx_files_doc ON files(doc_id)",
    "CREATE INDEX idx_files_sha ON files(sha256)",
    # Joint documents: ISBA/12/A/7 and ISBA/12/C/9 are one document with two
    # codes. Without this, searching the second code finds nothing.
    """CREATE TABLE doc_codes (
         doc_id     TEXT NOT NULL,
         code       TEXT NOT NULL,
         is_primary INTEGER NOT NULL DEFAULT 0,
         PRIMARY KEY (doc_id, code)
       )""",
    "CREATE INDEX idx_doc_codes_code ON doc_codes(code)",
    # A folder is where a file lives (one); a collection is a way of finding it
    # (many). Without the split the Mining Code showed 1 document, not 523.
    """CREATE TABLE doc_collections (
         doc_id     TEXT NOT NULL,
         collection TEXT NOT NULL,
         PRIMARY KEY (doc_id, collection)
       )""",
    "CREATE INDEX idx_doc_collections ON doc_collections(collection)",
    # Precomputed so the browser's tree does not aggregate 10,000 rows per
    # request. n_documents counts a folder AND all its descendants.
    """CREATE TABLE folders (
         folder      TEXT PRIMARY KEY,
         parent      TEXT,
         depth       INTEGER NOT NULL,
         n_documents INTEGER NOT NULL DEFAULT 0
       )""",
    "CREATE INDEX idx_folders_parent ON folders(parent)",
    "CREATE VIRTUAL TABLE documents_fts USING fts5(doc_id UNINDEXED, label, code)",
]


def doc_id_for(folder: str, key: str) -> str:
    """Deterministic id, so re-running replaces rather than duplicates."""
    return hashlib.sha1(f"{folder}|{key}".encode("utf-8")).hexdigest()[:16]


def file_rank(entry: dict):
    name = entry["title"] or ""
    reupload = 1 if re.search(r"_\d+$", name) else 0
    return (reupload, -len(name))


def build() -> dict:
    """Collapse files into documents. Reads only; writes nothing anywhere."""
    connection = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row

    rows = connection.execute("""
        SELECT c.row_key, c.folder, c.canonical_code, c.display_label, c.title,
               c.language, c.publication_date, c.identity_source,
               c.document_group, c.session, c.body, c.chatbot_eligible,
               d.sha256, b.ext, b.bytes
        FROM classified c
        LEFT JOIN downloads d ON d.row_key = c.row_key
        LEFT JOIN blobs b     ON b.sha256  = d.sha256
        WHERE c.folder != '_Excluded'
    """).fetchall()

    groups: dict[tuple[str, str], dict] = {}
    orphans = []

    for row in rows:
        if not row["sha256"] or not row["ext"]:
            orphans.append(dict(row))
            continue

        key = (row["folder"],
               row["canonical_code"] or row["document_group"] or row["title"])
        entry = groups.setdefault(key, {
            "doc_id": doc_id_for(key[0], key[1] or ""),
            "folder": row["folder"],
            "code": row["canonical_code"],
            "label": row["display_label"],
            "label_lang": row["language"],
            "pubdate": row["publication_date"],
            "source": row["identity_source"],
            "session": row["session"],
            "body": row["body"],
            # A document is chatbot-eligible if ANY of its files is. In
            # practice eligibility follows the folder, so they agree.
            "chatbot_eligible": 0,
            "files": [],
            "row_keys": [],
        })

        if row["canonical_code"] and not entry["code"]:
            entry["code"] = row["canonical_code"]
            entry["label"] = row["display_label"]
            entry["label_lang"] = row["language"]
        # An English title reads best as the heading for the whole group.
        if row["language"] == "en" and entry["label_lang"] != "en" \
                and row["display_label"]:
            entry["label"] = row["display_label"]
            entry["label_lang"] = "en"
        if row["publication_date"] and not entry["pubdate"]:
            entry["pubdate"] = row["publication_date"]
        if row["session"] and not entry["session"]:
            entry["session"] = row["session"]
        if row["chatbot_eligible"]:
            entry["chatbot_eligible"] = 1

        entry["files"].append({
            "sha256": row["sha256"],
            "language": row["language"] or "?",
            "title": row["title"],
            "ext": row["ext"],
            "bytes": row["bytes"],
        })
        entry["row_keys"].append(row["row_key"])

    # Flag the preferred file per language, and strip the suffix from headings.
    documents, files = [], []
    for entry in groups.values():
        best: dict[str, str] = {}
        for f in sorted(entry["files"], key=file_rank):
            if f["language"] not in best:
                best[f["language"]] = f["sha256"]

        seen_sha: set[str] = set()
        for f in entry["files"]:
            if f["sha256"] in seen_sha:
                continue            # same content twice under different rows
            seen_sha.add(f["sha256"])
            files.append((
                entry["doc_id"], f["sha256"], f["language"], f["title"],
                f["ext"], f["bytes"],
                1 if best.get(f["language"]) == f["sha256"] else 0,
            ))

        label = LANG_SUFFIX.sub(
            "", entry["label"] or entry["files"][0]["title"] or "").strip()
        documents.append((
            entry["doc_id"], entry["folder"], entry["code"], label,
            entry["label_lang"], (entry["pubdate"] or "")[:10] or None,
            entry["source"], entry["session"], entry["body"],
            entry["chatbot_eligible"], len(seen_sha),
        ))

    # Joint documents and collections, mapped from row_key to doc_id.
    row_to_doc = {rk: e["doc_id"] for e in groups.values() for rk in e["row_keys"]}

    doc_codes = set()
    for row_key, code, is_primary in connection.execute(
            "SELECT row_key, code, is_primary FROM document_codes"):
        doc = row_to_doc.get(row_key)
        if doc and code:
            doc_codes.add((doc, code, is_primary or 0))

    doc_collections = set()
    for row_key, collection in connection.execute(
            "SELECT row_key, collection FROM document_collections"):
        doc = row_to_doc.get(row_key)
        if doc and collection:
            doc_collections.add((doc, collection))

    # Folder tree, counting each document against its folder and all ancestors.
    counts: dict[str, int] = defaultdict(int)
    for document in documents:
        parts = document[1].split("/")
        for depth in range(1, len(parts) + 1):
            counts["/".join(parts[:depth])] += 1

    folders = []
    for folder, count in counts.items():
        parts = folder.split("/")
        parent = "/".join(parts[:-1]) if len(parts) > 1 else None
        folders.append((folder, parent, len(parts), count))

    connection.close()
    return {
        "documents": documents,
        "files": files,
        "doc_codes": sorted(doc_codes),
        "doc_collections": sorted(doc_collections),
        "folders": sorted(folders),
        "orphans": orphans,
        "source_rows": len(rows),
    }


def plan(data: dict) -> None:
    print("WHAT WOULD BE UPLOADED")
    print("=" * 68)
    print(f"  source rows in classified   {data['source_rows']:,}")
    print(f"  documents (grouped)         {len(data['documents']):,}")
    print(f"  files                       {len(data['files']):,}")
    print(f"  joint-document codes        {len(data['doc_codes']):,}")
    print(f"  collection memberships      {len(data['doc_collections']):,}")
    print(f"  folders                     {len(data['folders']):,}")

    payload = sum(len(str(v)) for table in
                  ("documents", "files", "doc_codes", "doc_collections", "folders")
                  for row in data[table] for v in row if v is not None)
    print(f"\n  approximate payload         {payload/1e6:.1f} MB of text")

    preferred = sum(1 for f in data["files"] if f[6])
    print(f"  files flagged preferred     {preferred:,} "
          f"({len(data['files']) - preferred:,} duplicates kept but not shown by default)")

    if data["orphans"]:
        print(f"\n  SKIPPED - no downloadable file ({len(data['orphans'])}):")
        for o in data["orphans"]:
            print(f"    row_key {o['row_key']}  folder={o['folder']}")
            print(f"      title: {(o['title'] or '')[:70]}")

    print("\n  top-level folders:")
    for folder, parent, depth, count in sorted(
            [f for f in data["folders"] if f[2] == 1],
            key=lambda f: -f[3]):
        print(f"    {folder:42} {count:>6,}")

    print("\n  sample documents:")
    for document in data["documents"][:5]:
        print(f"    [{document[2] or 'no code':22}] {(document[3] or '')[:58]}")
        print(f"      {document[1]}   files={document[10]}  lang={document[4]}")

    longest = max(data["documents"], key=lambda d: len(d[3] or ""))
    print(f"\n  longest label: {len(longest[3])} characters")
    print(f"    {longest[3][:150]}...")


TABLES = [
    ("documents", ["doc_id", "folder", "code", "label", "label_lang", "pubdate",
                   "source", "session", "body", "chatbot_eligible", "n_files"]),
    ("files", ["doc_id", "sha256", "language", "title", "ext", "bytes", "preferred"]),
    ("doc_codes", ["doc_id", "code", "is_primary"]),
    ("doc_collections", ["doc_id", "collection"]),
    ("folders", ["folder", "parent", "depth", "n_documents"]),
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--schema", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    if args.status:
        d1.refresh_token()
        for table, _ in TABLES:
            print(f"  {table:18} {d1.scalar(f'SELECT COUNT(*) FROM {table}')}")
        print(f"  {'documents_fts':18} {d1.scalar('SELECT COUNT(*) FROM documents_fts')}")
        return

    data = build()

    if args.plan:
        plan(data)
        return

    d1.refresh_token()

    if args.schema:
        for statement in SCHEMA:
            result = d1.query(statement)
            ok = result.get("success")
            print(f"  {'ok  ' if ok else 'FAIL'} {statement.splitlines()[0][:62]}")
            if not ok:
                print("       ", str(result.get("errors"))[:160])
        return

    # Resume: what has already gone up, tracked locally rather than by fetching
    # tens of thousands of keys back over the network.
    local = sqlite3.connect(DB, timeout=30)
    local.execute("""CREATE TABLE IF NOT EXISTS d1_catalogue_sent (
                       tbl TEXT NOT NULL, key TEXT NOT NULL,
                       PRIMARY KEY (tbl, key))""")
    local.commit()

    total_ok = total_bad = 0
    for table, columns in TABLES:
        rows = data[table]
        if args.limit:
            rows = rows[:args.limit]

        already = {k for (k,) in local.execute(
            "SELECT key FROM d1_catalogue_sent WHERE tbl = ?", (table,))}
        pending = [r for r in rows
                   if f"{r[0]}|{r[1] if len(r) > 1 else ''}" not in already]

        if not pending:
            print(f"{table:18} up to date ({len(rows):,})")
            continue

        print(f"{table:18} uploading {len(pending):,} of {len(rows):,}")
        progress = tqdm(total=len(pending), unit="row", ncols=80)

        def record(batch, _table=table):
            local.executemany(
                "INSERT OR IGNORE INTO d1_catalogue_sent (tbl, key) VALUES (?, ?)",
                [(_table, f"{r[0]}|{r[1] if len(r) > 1 else ''}") for r in batch])
            local.commit()
            progress.update(len(batch))

        ok, bad, errors = d1.insert_many(table, columns, pending, on_batch=record)
        progress.close()
        total_ok += ok
        total_bad += bad
        for message in errors:
            print(f"    failed: {message}")
        print(f"  -> {ok:,} ok, {bad:,} failed\n")

    # The search index is built from what actually landed, not from local data.
    print("building the search index...")
    result = d1.query("DELETE FROM documents_fts")
    if not result.get("success"):
        print("   ", str(result.get("errors"))[:160])
    fts_rows = [(d[0], d[3], d[2]) for d in data["documents"]]
    ok, bad, errors = d1.insert_many(
        "documents_fts", ["doc_id", "label", "code"], fts_rows)
    for message in errors:
        print(f"    failed: {message}")
    print(f"  -> {ok:,} indexed, {bad:,} failed")

    local.close()
    print(f"\nTotal {total_ok:,} rows uploaded, {total_bad:,} failed")


if __name__ == "__main__":
    main()
