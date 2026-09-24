"""
Recurring corpus update - the "cron job" (PROJECT_STATE Step 7).

Runs on a schedule on Luca's own machine (see schedule_update.py), because
the pipeline depends on data/metadata.sqlite, a 1.5 GB local catalogue that
would be painful to sync to a GitHub Actions runner. Updates are not
time-critical - ISA publishes session documents in batches a few times a
year - and every stage here is catch-up based, so a missed run (laptop
off, travelling) just means the next run does more. Nothing is lost.

WHAT IT DOES, AND WHAT IT DELIBERATELY DOES NOT
-------------------------------------------------
Two things run fully hands-off because they are genuinely safe to:

  1. harvest_webpages.py --apply
     Re-crawls ISA's website content pages. Has its own change detection,
     writes straight to D1 + Vectorize + R2, already contextual-aware.
     New or changed pages are picked up automatically.

  2. harvest_metadata.py  +  download_corpus.py
     Discover and download newly-published session documents. Both are
     resumable, deduplicate by content hash, and only ever APPEND to
     metadata.sqlite.

Then, for each newly-downloaded session document that is not yet in the
live corpus, a CONSERVATIVE incremental ingest: extract text, derive the
ISBA code from the page-1 header, chunk, contextual-embed, and write to
D1 + Vectorize + R2 - reusing ingest_local_files.py's mini-pipeline.

It does NOT run classify.py. That script DROPs and rebuilds the entire
`classified` table, which would discard the row-key-keyed work layered on
top of it (st_code recognition, citation-code demotions, folder proposals).
New documents get a derived code and a best-effort folder; anything the
derivation is unsure about lands in "Session-Documents-Incoming" and is
listed in the run summary for a human to reclassify properly later. A
slightly-wrong FOLDER on a new document, with the right code, text,
embedding and citation, is far better than the document being absent.

Usage:
    python scripts/weekly_update.py                 # full run
    python scripts/weekly_update.py --skip-web      # session docs only
    python scripts/weekly_update.py --dry-run       # discover + report, no writes
"""

from __future__ import annotations

import argparse
import os
import json
import re
import smtplib
import sqlite3
import subprocess
import sys
import time
import traceback
from email.mime.text import MIMEText
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1  # noqa: E402
import ingest_local_files as ilf  # noqa: E402  (reuse its mini-pipeline)
from build_chunks import chunk_pages  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
STATUS_PATH = ROOT / "data" / "last_update.json"
DEV_VARS = ROOT / ".dev.vars"

# ISBA session code in a document's own page-1 header (classify.py's pattern).
SESSION_CODE = re.compile(
    r"ISBA[/\-_ ]?(\d{1,2})[/\-_ ]?(LTC|FC|A|C|F)[/\-_ ]?"
    r"(?:(L|CRP|INF|WP)[./\-_ ]?)?(\d+)",
    re.IGNORECASE,
)
ST_CODE = re.compile(
    r"/ST[/\-_ ]?(SGB|AI|IC)[/\-_ ]?(\d{4})[/\-_ ]?(\d+)"
    r"(?:[/\-_ ]?(Rev|Add|Corr)\.?\s?(\d+))?",
    re.IGNORECASE,
)
MAX_HEADER_POS = 300

FALLBACK_FOLDER = "Session-Documents-Incoming"


# --------------------------------------------------------------- helpers

def run(cmd: list[str], label: str) -> tuple[bool, str]:
    print(f"\n=== {label} ===")
    # PYTHONIOENCODING=utf-8: without it, a child script's own stdout defaults
    # to the Windows console codepage (cp1252) whenever it isn't attached to
    # a real interactive terminal - exactly the case under Task Scheduler.
    # harvest_metadata.py's first real scheduled run crashed on printing a
    # plain "->" style arrow character in its own report, mid-run, after
    # everything up to that point had already succeeded. This fixes the
    # whole class rather than hunting down every non-ASCII character in
    # every script this launches.
    child_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=7200,
                            env=child_env)
    except subprocess.TimeoutExpired:
        return False, f"{label}: timed out after 2h"
    tail = (r.stdout or "")[-500:] + (r.stderr or "")[-500:]
    print(tail[-800:])
    return r.returncode == 0, tail


def derive_code(page1_text: str) -> str | None:
    text = page1_text or ""
    m = ST_CODE.search(text)
    if m and m.start() <= MAX_HEADER_POS:
        series, year, number = m.group(1), m.group(2), int(m.group(3))
        code = f"ISBA/ST/{series.upper()}/{year}/{number}"
        if m.group(4):
            code += f"/{m.group(4).title()}.{m.group(5)}"
        return code
    m = SESSION_CODE.search(text[:600])
    if m:
        session, body, series, number = m.group(1), m.group(2).upper(), m.group(3), m.group(4)
        parts = ["ISBA", session, body]
        if series:
            parts.append(series.upper())
        parts.append(number)
        return "/".join(parts)
    return None


def folder_from_code(code: str | None) -> str:
    if not code:
        return FALLBACK_FOLDER
    m = re.match(r"ISBA/(\d{1,3})/(A|C|LTC|FC|F)\b", code)
    if m:
        session, body = m.group(1), m.group(2)
        name = {"A": "Assembly", "C": "Council", "LTC": "LTC",
                "FC": "Finance-Committee", "F": "Finance-Committee"}[body]
        return f"Session-{session}/{name}"
    if re.match(r"ISBA/ST/(SGB|AI|IC)/", code):
        return "Internal-Documents"
    return FALLBACK_FOLDER


def read_watermark() -> str | None:
    """The download timestamp up to which we have already considered
    everything. None means no run has established a baseline yet."""
    if not STATUS_PATH.exists():
        return None
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8")).get("watermark")
    except Exception:  # noqa: BLE001
        return None


def new_downloads(conn: sqlite3.Connection, since: str) -> list[dict]:
    """downloads fetched AFTER the watermark that are not already in the
    corpus. The watermark matters: without it this also catches the ~175
    documents downloaded during the original build but deliberately
    excluded from the chatbot scope (individual-country DR submissions,
    working papers, questionnaires) - retroactively pulling those in is
    exactly wrong."""
    rows = conn.execute("""
        SELECT d.row_key, d.url, d.sha256, d.fetched_at,
               cl.title, cl.publication_date
        FROM downloads d
        LEFT JOIN classified cl ON cl.row_key = d.row_key
        WHERE d.status = 'ok' AND d.sha256 IS NOT NULL
          AND d.fetched_at > ?
          AND d.sha256 NOT IN (SELECT DISTINCT sha256 FROM chunks)
        GROUP BY d.sha256
    """, (since,)).fetchall()
    return [{"row_key": r[0], "url": r[1], "sha256": r[2], "fetched_at": r[3],
             "title": r[4], "date": r[5]} for r in rows]


def max_fetched_at(conn: sqlite3.Connection) -> str:
    return conn.execute(
        "SELECT COALESCE(MAX(fetched_at), '') FROM downloads WHERE status='ok'"
    ).fetchone()[0]


def notify(subject: str, body: str) -> None:
    """Email a run summary via Gmail (same mechanism as the sister project),
    if credentials are in .dev.vars; otherwise just print - the status file
    is always written regardless."""
    creds = {}
    if DEV_VARS.exists():
        for line in DEV_VARS.read_text(encoding="utf-8", errors="replace").splitlines():
            k, _, v = line.partition("=")
            creds[k.strip()] = v.strip().strip('"').strip("'")
    user = creds.get("GMAIL_USER")
    pw = creds.get("GMAIL_APP_PASSWORD")
    to = creds.get("UPDATE_DIGEST_TO") or user
    if not (user and pw and to):
        print(f"\n[no email creds in .dev.vars - summary not sent]\n{subject}\n{body}")
        return
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
        print(f"\n[summary emailed to {to}]")
    except Exception as e:  # noqa: BLE001
        print(f"\n[email failed: {e}]\n{subject}\n{body}")


# --------------------------------------------------------------- main

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-web", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    started = time.time()
    lines: list[str] = []
    ok = True
    prior_watermark = read_watermark()
    new_watermark = None

    try:
        d1.refresh_token()

        if not args.skip_web and not args.dry_run:
            web_ok, web_tail = run(
                ["python", "scripts/harvest_webpages.py", "--apply", "--yes"],
                "website re-crawl (new pages only)")
            ok = ok and web_ok
            lines.append(f"website re-crawl: {'ok' if web_ok else 'FAILED'}")

        if not args.dry_run:
            for cmd, label in [
                (["python", "scripts/harvest_metadata.py"], "catalogue harvest"),
                (["python", "scripts/download_corpus.py"], "download catalogue files"),
                (["python", "scripts/harvest_curated_pages.py", "--apply"],
                 "refresh curated-page document links"),
                (["python", "scripts/harvest_luca_pages.py", "--apply"],
                 "refresh listed-page document links"),
                # The gap-check FETCHES every not-yet-seen page link and
                # compares by CONTENT HASH - filenames lie (WordPress
                # re-uploads the same PDF under a new path). Only a
                # genuinely-new SHA gets ingested; a re-upload's URL is
                # recorded so it is skipped forever after. First run is
                # slow (~1,400 fetches, ~30 min); every run after is quick.
                (["python", "scripts/page_document_gapcheck.py", "--apply"],
                 "page-linked document gap-check"),
            ]:
                s_ok, tail = run(cmd, label)
                ok = ok and s_ok
                lines.append(f"{label}: {'ok' if s_ok else 'FAILED'}")
                if "gap-check" in label:
                    lines.append("  " + "\n  ".join(tail.strip().splitlines()[-8:]))

        conn = sqlite3.connect(DB)
        watermark = prior_watermark
        new_watermark = max_fetched_at(conn)

        if watermark is None and not args.dry_run:
            # First real run: record where we are, ingest nothing. Everything
            # currently on disk is either already in the corpus or was
            # deliberately excluded - see new_downloads()'s docstring.
            STATUS_PATH.write_text(json.dumps({
                "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ok": True, "watermark": new_watermark,
                "summary": "Baseline run: watermark established, nothing ingested.",
            }, indent=2), encoding="utf-8")
            notify("[DAVA corpus update] baseline established",
                   f"First run. Watermark set to {new_watermark}. Nothing ingested - "
                   f"every later run only considers documents downloaded after this point.")
            print("Baseline established, nothing ingested.")
            conn.close()
            sys.exit(0)

        if args.dry_run and watermark is None:
            lines.append(f"\nNo baseline established yet. A first real run would set the "
                          f"watermark to {new_watermark} and ingest nothing; every run after "
                          f"that reports newly-downloaded documents here.")
            pending = []
        else:
            pending = new_downloads(conn, watermark or "")
            lines.append(f"\nnew documents downloaded since last run: {len(pending)}")

        if args.dry_run:
            for p in pending[:40]:
                print(f"  {p['sha256'][:12]}  {p['title'] or p['url']}")
            lines.append("(dry run - nothing ingested)")
        else:
            ingested = 0
            no_code = []       # new since watermark, but no derivable code - NOT auto-ingested
            errors = []
            log = ilf.init_log()
            for p in pending:
                # download_corpus.blob_path(): data/downloads/<sha[:2]>/<sha>.<ext>
                shard = ROOT / "data" / "downloads" / p["sha256"][:2]
                hits = list(shard.glob(f"{p['sha256']}.*"))
                if not hits:
                    errors.append(f"{p['sha256'][:12]}: file not found on disk")
                    continue
                local = hits[0]
                try:
                    pages = ilf.extract_pages(local)
                    code = derive_code(pages[0][1] if pages else "")
                    # No code in the header -> not an official numbered ISA
                    # document. Could be a new country submission, a working
                    # paper, a questionnaire - exactly the material the
                    # corpus deliberately scopes out. Report it, don't guess.
                    if not code:
                        no_code.append(f"{p['title'] or local.name}  ({p['url']})")
                        continue
                    folder = folder_from_code(code)
                    entry = {
                        "file": str(local), "title": p["title"] or code,
                        "date": (p["date"] or "")[:10] or None, "folder": folder,
                        "tier": "primary", "language": "en", "code": code,
                    }
                    n = ilf.process_file(entry, local.parent, apply=True, log=log)
                    ingested += n
                    if n:
                        conn.execute(
                            "INSERT OR IGNORE INTO classified "
                            "(row_key, folder, display_label, canonical_code, publication_date, language) "
                            "VALUES (?,?,?,?,?,?)",
                            (p["row_key"], folder, entry["title"], code, entry["date"], "en"))
                        conn.commit()
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{p['sha256'][:12]}: {str(e)[:160]}")
            log.close()

            lines.append(f"chunks ingested: {ingested} (from {ingested and '≥1' or '0'} coded document(s))")
            if no_code:
                lines.append(f"\n{len(no_code)} new file(s) had NO ISBA code in their header "
                              f"- NOT auto-ingested, review whether any belong in scope:")
                lines += [f"  {c}" for c in no_code[:30]]
                if len(no_code) > 30:
                    lines.append(f"  ... and {len(no_code) - 30} more")
            if errors:
                ok = False
                lines.append(f"\n{len(errors)} error(s):")
                lines += [f"  {e}" for e in errors]
        conn.close()

    except Exception:  # noqa: BLE001
        ok = False
        lines.append("\nUNHANDLED ERROR:\n" + traceback.format_exc())

    elapsed = int(time.time() - started)
    summary = "\n".join(lines)
    # Advance the watermark ONLY on a clean run and only if we're not in a
    # dry run - a failed run keeps the old watermark so the next run
    # re-covers the same window rather than skipping past whatever broke.
    keep_watermark = (new_watermark if (ok and not args.dry_run and new_watermark)
                       else (prior_watermark or ""))
    STATUS_PATH.write_text(json.dumps({
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": ok, "elapsed_seconds": elapsed,
        "watermark": keep_watermark, "summary": summary,
    }, indent=2), encoding="utf-8")

    subject = f"[DAVA corpus update] {'ok' if ok else 'ATTENTION NEEDED'} - {time.strftime('%Y-%m-%d')}"
    notify(subject, summary + f"\n\n(ran in {elapsed // 60}m {elapsed % 60}s)")
    print("\n" + subject + "\n" + summary)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
