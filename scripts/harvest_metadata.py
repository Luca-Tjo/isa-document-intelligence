"""
Harvest document metadata from the ISA WordPress site.

WHY THIS EXISTS
---------------
The CSV inventory gives us 24,458 files, but many are named only by UN symbol
number (e.g. "2603309A") which reveals nothing about session, body or document
number. The WordPress `media` API is no help — its titles are byte-identical to
the CSV slugs.

However, isa.org.jm runs several custom post types that form a genuine document
catalogue. The `documents` type alone holds ~1,800 entries titled with canonical
codes ("ISBA/31/A/CRP.4"), each linking to all six language versions.

The file URL is the join key: the catalogue says "ISBA/31/C/6 lives at this URL",
and the CSV says "this URL is file 2603309A". Matching them gives every file a
proper identity.

The catalogue's list endpoints do NOT include file links — those appear only on
each entry's own public page — so we must fetch each page individually.

BEHAVIOUR
---------
- Resumable: progress is stored in SQLite; re-running skips completed work.
- Polite: a delay between requests so we do not overload the ISA server.
- Tolerant: individual failures are logged and skipped, never fatal.

Usage:
    python scripts/harvest_metadata.py                 # harvest everything
    python scripts/harvest_metadata.py --report-only   # just re-print the report
"""

from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
import time
from pathlib import Path

import requests
from tqdm import tqdm

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE = "https://isa.org.jm/wp-json/wp/v2"

# Post types that catalogue documents, in rough order of value to us.
POST_TYPES = [
    "documents",            # ~1,800 — canonical ISBA codes, the big prize
    "isa_dr_document",      # ~141  — draft regulation submissions
    "publications",         # ~129  — human-titled publications
    "mining_code",
    "statements_speeches",
    "workshops",
    "briefing_papers",
    "brochures",
    "maps",
    "contractor",
    "stakeholder_response",
]

# Taxonomies worth harvesting as browser filter facets.
TAXONOMIES = [
    "dr_submitter",
    "draft_regulation",
    "dr_document_type",
    "dr_issue_group",
    "publications_category",
    "mining_type",
    "mining_category",
    "workshop_year",
    "statements_speeches_year",
    "map_category",
    "contractor-category",
]

# --------------------------------------------------------------------------
# Rate limiting — deliberately cautious.
#
# isa.org.jm is a live production site. This script is strictly SEQUENTIAL
# (one request at a time, never concurrent), and additionally:
#
#   - waits BASE_DELAY between every request
#   - backs off automatically if the server slows down or returns errors
#   - honours any Retry-After header the server sends
#   - aborts entirely if the server appears to be in distress
#
# Slower is fine. A harvest that takes an hour and harms nothing is strictly
# better than one that takes ten minutes and degrades the ISA website.
# --------------------------------------------------------------------------

BASE_DELAY = 1.0            # seconds between requests (~1 req/sec)
MAX_DELAY = 8.0             # ceiling when backing off
SLOW_RESPONSE = 2.5         # seconds — above this we ease off
CONSECUTIVE_ERROR_LIMIT = 5 # trigger a recovery pause, not an immediate abort
RECOVERY_PAUSE = 60         # seconds to stand down before checking again
MAX_RECOVERIES = 3          # give up only if the server is genuinely unwell

TIMEOUT = 30
MAX_RETRIES = 3

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "metadata.sqlite"
DEFAULT_CSV = Path.home() / "Downloads" / "isa_public_document_inventory (1).csv"

FILE_LINK_PATTERN = re.compile(
    r'https?://[^"\'<>\s]*wp-content/uploads/[^"\'<>\s]+?\.(?:pdf|docx?|xlsx?|pptx|txt)',
    re.IGNORECASE,
)

session = requests.Session()
session.headers.update({
    "User-Agent": "ISA-Document-Intelligence/1.0 (internal ISA tool; contact ltjossem@isa.org.jm)"
})


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def normalise_url(url: str) -> str:
    """Strip protocol and www so URLs from different sources compare equal."""
    url = re.sub(r"^https?://", "", url.strip(), flags=re.IGNORECASE)
    url = re.sub(r"^www\.", "", url, flags=re.IGNORECASE)
    return url.lower()


class ServerDistress(RuntimeError):
    """Raised when the ISA server appears to be struggling — we stop, not retry."""


class Throttle:
    """
    Adaptive pacing that protects the ISA server.

    Starts at BASE_DELAY and slows down when the server shows signs of strain:
    slow responses, rate-limit replies, or server-side errors. Speeds back up
    only gradually once things are healthy again.
    """

    def __init__(self) -> None:
        self.delay = BASE_DELAY
        self.consecutive_errors = 0
        self.backoff_events = 0
        self.recoveries = 0

    def _health_check(self) -> bool:
        """Is the server genuinely unwell, or was that a transient blip?"""
        try:
            started = time.monotonic()
            response = session.get(f"{BASE}/documents", params={"per_page": 1}, timeout=TIMEOUT)
            return response.status_code == 200 and (time.monotonic() - started) < 10
        except Exception:
            return False

    def wait(self) -> None:
        time.sleep(self.delay)

    def record_success(self, elapsed: float) -> None:
        self.consecutive_errors = 0
        if elapsed > SLOW_RESPONSE:
            # Server is taking its time — give it room.
            self.delay = min(self.delay * 1.5, MAX_DELAY)
            self.backoff_events += 1
        elif self.delay > BASE_DELAY:
            # Recover gently, never snapping straight back to full speed.
            self.delay = max(BASE_DELAY, self.delay * 0.9)

    def record_error(self, retry_after: float | None = None) -> None:
        self.consecutive_errors += 1
        self.backoff_events += 1

        if self.consecutive_errors >= CONSECUTIVE_ERROR_LIMIT:
            self._recover()
            return

        if retry_after is not None:
            time.sleep(min(retry_after, 120))
        self.delay = min(self.delay * 2, MAX_DELAY)

    def _recover(self) -> None:
        """
        Stand down, then establish whether the server is genuinely unwell.

        A run of failures is usually a transient network blip rather than a
        struggling server. Aborting an 80%-complete harvest over a momentary
        drop wastes an hour of polite crawling — but continuing to hammer a
        site that really is in trouble is worse. So we pause, then ask.
        """
        self.recoveries += 1
        if self.recoveries > MAX_RECOVERIES:
            raise ServerDistress(
                f"Aborting after {MAX_RECOVERIES} recovery attempts. The ISA server "
                "is not responding healthily. Progress is saved; re-run later to resume."
            )

        print(f"\n  {self.consecutive_errors} consecutive failures — pausing "
              f"{RECOVERY_PAUSE}s before checking whether the server is healthy "
              f"(recovery {self.recoveries}/{MAX_RECOVERIES})...")
        time.sleep(RECOVERY_PAUSE)

        if not self._health_check():
            raise ServerDistress(
                "Server did not respond healthily after standing down. Stopping "
                "rather than adding load. Progress is saved; re-run later to resume."
            )

        # Healthy again — resume, but more slowly than before.
        self.consecutive_errors = 0
        self.delay = min(max(self.delay * 2, BASE_DELAY * 2), MAX_DELAY)
        print(f"  Server responding normally. Resuming at {self.delay:.1f}s between requests.")


throttle = Throttle()


def _retry_after_seconds(response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return 30.0


def _request(url: str, params: dict | None = None):
    """Single throttled GET, honouring server backpressure."""
    for attempt in range(MAX_RETRIES):
        started = time.monotonic()
        try:
            response = session.get(url, params=params, timeout=TIMEOUT)
        except Exception:
            throttle.record_error()
            continue

        elapsed = time.monotonic() - started

        # WordPress returns 400 when paging past the last page — not an error.
        if response.status_code == 400:
            throttle.record_success(elapsed)
            return response

        # Explicit backpressure: rate limited, or the server is overloaded.
        if response.status_code == 429 or response.status_code == 503:
            throttle.record_error(_retry_after_seconds(response))
            continue

        # A 500 with a substantial body is a BROKEN PAGE, not a struggling
        # server — several ISA publication pages render their content and then
        # hit a PHP error. The markup before the crash still holds the file
        # links, so the body is returned for parsing rather than discarded.
        #
        # This matters: Technical Study 17's PDF is only discoverable this way,
        # since its filename (berlinrep-web.pdf) bears no relation to its title.
        if response.status_code >= 500:
            throttle.record_success(elapsed)
            return response if len(response.text) > 1000 else None

        if response.status_code >= 400:
            throttle.record_success(elapsed)
            return None

        throttle.record_success(elapsed)
        return response

    return None


def get_json(url: str, params: dict | None = None):
    response = _request(url, params)
    if response is None or response.status_code == 400:
        return None, getattr(response, "headers", None)
    try:
        return response.json(), response.headers
    except ValueError:
        return None, response.headers


def get_text(url: str) -> str | None:
    """
    Fetch page markup.

    Returns the body for 5xx responses too — see _request. Broken ISA pages
    still contain their file links in the markup rendered before the crash.
    """
    response = _request(url)
    if response is None:
        return None
    if 400 <= response.status_code < 500:
        return None
    return response.text


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def migrate_legacy_schema(connection: sqlite3.Connection) -> None:
    """
    Drop csv_rows if it predates the synthetic-primary-key fix.

    The original schema used the CSV's id column as the primary key, which
    silently lost 68 rows to collisions. CREATE TABLE IF NOT EXISTS will not
    replace it, so the stale table must go before the new schema is applied.
    Only the inventory table is affected — harvested catalogue pages are kept.
    """
    exists = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='csv_rows'"
    ).fetchone()
    if not exists:
        return

    columns = {row[1] for row in connection.execute("PRAGMA table_info(csv_rows)")}
    if "wp_id" not in columns:
        print("  Migrating: dropping outdated csv_rows table (will be reloaded)")
        connection.execute("DROP TABLE csv_rows")
        connection.execute("DELETE FROM harvest_state WHERE key = 'csv_loaded'")
        connection.commit()


def init_db(connection: sqlite3.Connection) -> None:
    # harvest_state must exist before the migration can clear its flags.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS harvest_state (key TEXT PRIMARY KEY, value TEXT)"
    )
    migrate_legacy_schema(connection)

    connection.executescript("""
        CREATE TABLE IF NOT EXISTS cms_posts (
            post_type    TEXT NOT NULL,
            post_id      INTEGER NOT NULL,
            title        TEXT,
            slug         TEXT,
            link         TEXT,
            excerpt      TEXT,      -- content body: often the human-readable title
            date         TEXT,
            page_fetched INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (post_type, post_id)
        );

        CREATE TABLE IF NOT EXISTS cms_files (
            post_type      TEXT NOT NULL,
            post_id        INTEGER NOT NULL,
            file_url       TEXT NOT NULL,
            normalised_url TEXT NOT NULL,
            PRIMARY KEY (post_id, normalised_url)
        );
        CREATE INDEX IF NOT EXISTS idx_cms_files_url ON cms_files(normalised_url);

        CREATE TABLE IF NOT EXISTS cms_terms (
            taxonomy  TEXT NOT NULL,
            term_id   INTEGER NOT NULL,
            name      TEXT,
            slug      TEXT,
            PRIMARY KEY (taxonomy, term_id)
        );

        CREATE TABLE IF NOT EXISTS post_terms (
            post_id  INTEGER NOT NULL,
            taxonomy TEXT NOT NULL,
            term_id  INTEGER NOT NULL,
            PRIMARY KEY (post_id, taxonomy, term_id)
        );

        -- NOTE: row_key is a synthetic primary key, NOT the CSV's id column.
        --
        -- 247 rows have a blank id. Using the CSV id as the primary key made
        -- SQLite auto-assign values to those, which later collided with real
        -- ids arriving further down the file — and INSERT OR REPLACE silently
        -- overwrote 68 rows. The CSV's id is now just an ordinary column.
        CREATE TABLE IF NOT EXISTS csv_rows (
            row_key        INTEGER PRIMARY KEY AUTOINCREMENT,
            wp_id          INTEGER,          -- CSV id; blank for uploads_file rows
            source         TEXT,
            title          TEXT,
            status         TEXT,
            mime           TEXT,
            date           TEXT,
            url            TEXT NOT NULL UNIQUE,   -- raw URL is genuinely unique
            normalised_url TEXT NOT NULL,
            ext            TEXT,
            bytes          INTEGER,
            file_exists    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_csv_url ON csv_rows(normalised_url);
        CREATE INDEX IF NOT EXISTS idx_csv_wpid ON csv_rows(wp_id);

        CREATE TABLE IF NOT EXISTS harvest_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    connection.commit()


def mark_done(connection: sqlite3.Connection, key: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO harvest_state (key, value) VALUES (?, 'done')", (key,)
    )
    connection.commit()


def is_done(connection: sqlite3.Connection, key: str) -> bool:
    row = connection.execute(
        "SELECT value FROM harvest_state WHERE key = ?", (key,)
    ).fetchone()
    return row is not None and row[0] == "done"


# --------------------------------------------------------------------------
# Harvest stages
# --------------------------------------------------------------------------

def load_csv(connection: sqlite3.Connection, csv_path: Path) -> int:
    """
    Load the CSV inventory so the join can happen entirely in SQL.

    Verifies that the row count stored matches the row count parsed. An earlier
    version lost 68 rows silently to primary-key collisions, so this now fails
    loudly rather than quietly under-reporting the corpus.
    """
    if is_done(connection, "csv_loaded_v2"):
        count = connection.execute("SELECT COUNT(*) FROM csv_rows").fetchone()[0]
        print(f"  CSV already loaded ({count:,} rows) — skipping")
        return count

    if not csv_path.exists():
        sys.exit(f"CSV not found at: {csv_path}\nPass a path with --csv")

    # Rebuild from scratch so a corrected schema always takes effect.
    connection.execute("DROP TABLE IF EXISTS csv_rows")
    connection.commit()
    init_db(connection)

    rows = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append((
                int(row["id"]) if (row.get("id") or "").isdigit() else None,
                row["source"], row["title"], row["status"], row["mime"],
                row["date"], row["url"], normalise_url(row["url"]),
                row["ext"],
                int(row["bytes"]) if (row.get("bytes") or "").isdigit() else 0,
                1 if row["file_exists"] == "1" else 0,
            ))

    connection.executemany(
        """INSERT INTO csv_rows
           (wp_id, source, title, status, mime, date, url, normalised_url, ext, bytes, file_exists)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    connection.commit()

    stored = connection.execute("SELECT COUNT(*) FROM csv_rows").fetchone()[0]
    if stored != len(rows):
        sys.exit(
            f"ROW LOSS DETECTED: parsed {len(rows):,} rows but stored {stored:,}. "
            "Refusing to continue with an incomplete inventory."
        )

    mark_done(connection, "csv_loaded_v2")
    print(f"  Loaded {stored:,} CSV rows (verified against {len(rows):,} parsed)")
    return stored


def harvest_post_list(connection: sqlite3.Connection, post_type: str) -> int:
    """Page through a post type's list endpoint, storing the summary records."""
    if is_done(connection, f"list:{post_type}"):
        count = connection.execute(
            "SELECT COUNT(*) FROM cms_posts WHERE post_type = ?", (post_type,)
        ).fetchone()[0]
        print(f"  {post_type:<22} already listed ({count:,}) — skipping")
        return count

    # Ask the API how much there is, so "finished" can be verified rather than
    # inferred. Without this, a failed request mid-pagination is indistinguishable
    # from reaching the end — and the post type would be marked complete with
    # missing entries that are never retried.
    first, headers = get_json(f"{BASE}/{post_type}", {"per_page": 1})
    if headers is None:
        print(f"  {post_type:<22} could not reach API — leaving for a later run")
        return 0

    expected = int(headers.get("X-WP-Total", 0) or 0)
    expected_pages = int(headers.get("X-WP-TotalPages", 0) or 0)

    if expected == 0:
        mark_done(connection, f"list:{post_type}")
        print(f"  {post_type:<22} 0 entries")
        return 0

    total_stored = 0
    failed_pages = []
    page = 1
    while True:
        data, headers = get_json(f"{BASE}/{post_type}", {"per_page": 100, "page": page})
        if data is None:
            # Distinguish a genuine end-of-results from a failed request.
            if expected_pages and page <= ((expected + 99) // 100):
                failed_pages.append(page)
                page += 1
                throttle.wait()
                continue
            break
        if not data:
            break

        records = []
        term_links = []
        for item in data:
            # Content body frequently holds the human-readable title.
            excerpt = ""
            content = item.get("content")
            if isinstance(content, dict):
                excerpt = re.sub(r"<[^>]+>", " ", content.get("rendered", ""))
                excerpt = re.sub(r"\s+", " ", excerpt).strip()[:2000]

            records.append((
                post_type,
                item["id"],
                (item.get("title") or {}).get("rendered", ""),
                item.get("slug", ""),
                item.get("link", ""),
                excerpt,
                item.get("date", ""),
            ))

            # Taxonomy assignments appear as top-level keys holding term IDs.
            for taxonomy in TAXONOMIES:
                value = item.get(taxonomy)
                if isinstance(value, list):
                    term_links.extend((item["id"], taxonomy, t) for t in value)
                elif isinstance(value, int):
                    term_links.append((item["id"], taxonomy, value))

        connection.executemany(
            """INSERT OR IGNORE INTO cms_posts
               (post_type, post_id, title, slug, link, excerpt, date)
               VALUES (?,?,?,?,?,?,?)""",
            records,
        )
        if term_links:
            connection.executemany(
                "INSERT OR IGNORE INTO post_terms (post_id, taxonomy, term_id) VALUES (?,?,?)",
                term_links,
            )
        connection.commit()

        total_stored += len(records)
        if len(data) < 100:
            break
        page += 1
        throttle.wait()

    stored = connection.execute(
        "SELECT COUNT(*) FROM cms_posts WHERE post_type = ?", (post_type,)
    ).fetchone()[0]

    # Only record completion when everything the API advertised is actually
    # stored. Otherwise leave it unmarked so the next run retries.
    if stored >= expected and not failed_pages:
        mark_done(connection, f"list:{post_type}")
        print(f"  {post_type:<22} {stored:,} entries (API reported {expected:,})")
    else:
        print(f"  {post_type:<22} INCOMPLETE — stored {stored:,} of {expected:,}"
              f"{f', {len(failed_pages)} page(s) failed' if failed_pages else ''}"
              f" — will retry on next run")
    return stored


def harvest_taxonomies(connection: sqlite3.Connection) -> None:
    if is_done(connection, "taxonomies"):
        print("  Taxonomies already harvested — skipping")
        return

    failed = []
    for taxonomy in TAXONOMIES:
        data, headers = get_json(f"{BASE}/{taxonomy}", {"per_page": 100})

        # A failed request must not be mistaken for an empty taxonomy — that
        # would silently drop a whole set of browser filter facets.
        if data is None:
            failed.append(taxonomy)
            throttle.wait()
            continue

        if data:
            connection.executemany(
                "INSERT OR REPLACE INTO cms_terms (taxonomy, term_id, name, slug) VALUES (?,?,?,?)",
                [(taxonomy, t["id"], t.get("name", ""), t.get("slug", "")) for t in data],
            )
            connection.commit()

            # Taxonomies with more than 100 terms would need paging; none
            # currently do, but say so loudly rather than truncating quietly.
            reported = int((headers or {}).get("X-WP-Total", 0) or 0)
            if reported > len(data):
                print(f"  WARNING: {taxonomy} has {reported} terms but only "
                      f"{len(data)} fetched — paging needed")
        throttle.wait()

    total = connection.execute("SELECT COUNT(*) FROM cms_terms").fetchone()[0]
    if failed:
        print(f"  {total:,} terms harvested — {len(failed)} taxonomies failed "
              f"({', '.join(failed)}) — will retry on next run")
    else:
        mark_done(connection, "taxonomies")
        print(f"  {total:,} taxonomy terms harvested across "
              f"{len(TAXONOMIES)} taxonomies")


def harvest_file_links(connection: sqlite3.Connection) -> None:
    """
    Fetch each catalogue entry's public page and extract its file links.

    This is the slow part — the list endpoints omit file links entirely, so
    there is no alternative to visiting each page. Progress is recorded per
    post so an interrupted run resumes where it stopped.
    """
    pending = connection.execute(
        "SELECT post_type, post_id, link FROM cms_posts WHERE page_fetched = 0 AND link != ''"
    ).fetchall()

    if not pending:
        print("  All catalogue pages already fetched — skipping")
        return

    estimate = len(pending) * BASE_DELAY / 60
    print(f"  Fetching {len(pending):,} catalogue pages "
          f"(~{estimate:.0f} min at {1 / BASE_DELAY:.1f} requests/sec, sequential)")
    print("  Pace adapts automatically if the ISA server shows any strain.")

    failures = 0
    for post_type, post_id, link in tqdm(pending, unit="page", ncols=80):
        html = get_text(link)
        if html is None:
            failures += 1
            continue

        urls = {normalise_url(u): u for u in FILE_LINK_PATTERN.findall(html)}
        if urls:
            connection.executemany(
                """INSERT OR IGNORE INTO cms_files
                   (post_type, post_id, file_url, normalised_url) VALUES (?,?,?,?)""",
                [(post_type, post_id, original, norm) for norm, original in urls.items()],
            )

        connection.execute(
            "UPDATE cms_posts SET page_fetched = 1 WHERE post_type = ? AND post_id = ?",
            (post_type, post_id),
        )
        connection.commit()
        throttle.wait()

    if failures:
        print(f"  {failures} pages could not be fetched (logged, not fatal)")


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

# A genuine UN document symbol filename is 6-7 digits plus an optional single
# language letter, and nothing else: 2301057A, 2002441e, 2222614S.
#
# Matching merely "starts with six digits" wrongly sweeps in date-prefixed
# working documents such as "20250710 - EFFECTIVE CONTROL PROVISIONS", which
# badly understates how many real UN symbols the catalogue recovered.
UN_SYMBOL_SQL = r"^\d{6,7}[A-Za-z]?(\.pdf)?$"


def print_report(connection: sqlite3.Connection) -> None:
    connection.create_function(
        "REGEXP", 2,
        lambda pattern, value: bool(re.match(pattern, value or "", re.IGNORECASE)),
    )

    def scalar(sql: str, params=()) -> int:
        return connection.execute(sql, params).fetchone()[0]

    live = scalar("SELECT COUNT(*) FROM csv_rows WHERE file_exists = 1")
    # COUNT DISTINCT on row_key: 17 URLs collide once normalised (http/https and
    # www variants of the same file), so a plain COUNT would inflate coverage.
    matched = scalar("""
        SELECT COUNT(DISTINCT c.row_key) FROM csv_rows c
        JOIN cms_files f ON f.normalised_url = c.normalised_url
        WHERE c.file_exists = 1
    """)
    un_symbol_total = scalar(
        "SELECT COUNT(*) FROM csv_rows WHERE file_exists = 1 AND title REGEXP ?",
        (UN_SYMBOL_SQL,),
    )
    un_symbol_matched = scalar("""
        SELECT COUNT(DISTINCT c.row_key) FROM csv_rows c
        JOIN cms_files f ON f.normalised_url = c.normalised_url
        WHERE c.file_exists = 1 AND c.title REGEXP ?
    """, (UN_SYMBOL_SQL,))

    print("\n" + "=" * 68)
    print("HARVEST REPORT")
    print("=" * 68)

    print("\nCatalogue entries by type:")
    for post_type, count, fetched in connection.execute("""
        SELECT post_type, COUNT(*), SUM(page_fetched) FROM cms_posts
        GROUP BY post_type ORDER BY COUNT(*) DESC
    """):
        print(f"  {post_type:<24} {count:>6,}  (pages fetched: {fetched or 0:,})")

    total_files = scalar("SELECT COUNT(*) FROM cms_files")
    print(f"\nFile links discovered:      {total_files:>7,}")

    print(f"\nCSV coverage:")
    print(f"  Live CSV rows:            {live:>7,}")
    print(f"  Matched to catalogue:     {matched:>7,}  ({100 * matched / max(live, 1):.1f}%)")
    print(f"  Unmatched:                {live - matched:>7,}")

    print(f"\nUN-symbol-named files (the ones filenames cannot identify):")
    print(f"  Total in CSV:             {un_symbol_total:>7,}")
    print(f"  Recovered via catalogue:  {un_symbol_matched:>7,}"
          f"  ({100 * un_symbol_matched / max(un_symbol_total, 1):.1f}%)")
    print(f"  Still unidentified:       {un_symbol_total - un_symbol_matched:>7,}"
          f"  → Step 5b reads page 1 to find the code printed inside")

    print("\nTaxonomy facets available for filtering:")
    for taxonomy, count in connection.execute("""
        SELECT taxonomy, COUNT(*) FROM cms_terms GROUP BY taxonomy ORDER BY COUNT(*) DESC
    """):
        print(f"  {taxonomy:<26} {count:>4} terms")

    # ----------------------------------------------------------------------
    # Completeness — surface gaps rather than letting them pass silently.
    # ----------------------------------------------------------------------
    print("\nCompleteness check:")
    problems = []

    unlisted = [pt for pt in POST_TYPES if not is_done(connection, f"list:{pt}")]
    if unlisted:
        problems.append(f"post types not fully listed: {', '.join(unlisted)}")

    if not is_done(connection, "taxonomies"):
        problems.append("taxonomy harvest incomplete")

    unfetched = connection.execute(
        "SELECT post_type, COUNT(*) FROM cms_posts WHERE page_fetched = 0 AND link != '' GROUP BY post_type"
    ).fetchall()
    for post_type, count in unfetched:
        problems.append(f"{count} unfetched page(s) in {post_type}")

    orphans = scalar("SELECT COUNT(*) FROM cms_posts WHERE link = ''")
    if orphans:
        problems.append(f"{orphans} catalogue entries have no page link")

    if problems:
        for problem in problems:
            print(f"  ! {problem}")
        print("  Re-run the script to retry — completed work is skipped.")
    else:
        print("  All catalogue entries listed and all pages fetched.")

    print("\nSample of recovered identities:")
    for code, title, csv_title in connection.execute("""
        SELECT p.title, p.excerpt, c.title FROM cms_posts p
        JOIN cms_files f ON f.post_id = p.post_id
        JOIN csv_rows c ON c.normalised_url = f.normalised_url
        WHERE p.post_type = 'documents' AND c.title GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]*'
        LIMIT 8
    """):
        summary = (title or "")[:58]
        print(f"  {csv_title:<14} -> {code}")
        if summary:
            print(f"  {'':14}    {summary}...")
    print()


# --------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Harvest ISA WordPress document metadata")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    init_db(connection)

    if not args.report_only:
        try:
            print("\n[1/4] Loading CSV inventory")
            load_csv(connection, args.csv)

            print("\n[2/4] Listing catalogue entries")
            for post_type in POST_TYPES:
                harvest_post_list(connection, post_type)

            print("\n[3/4] Harvesting taxonomy terms")
            harvest_taxonomies(connection)

            print("\n[4/4] Fetching catalogue pages for file links")
            harvest_file_links(connection)

        except ServerDistress as error:
            print(f"\n*** STOPPED FOR THE SERVER'S SAKE ***\n{error}\n")
            print_report(connection)
            connection.close()
            sys.exit(2)

        except KeyboardInterrupt:
            print("\nInterrupted — progress saved. Re-run to resume.\n")
            connection.close()
            sys.exit(130)

        if throttle.backoff_events:
            print(f"\n  Note: eased off {throttle.backoff_events} time(s) when the "
                  f"server slowed. Final pace: {throttle.delay:.1f}s between requests.")

    print_report(connection)
    print(f"Database: {DB_PATH}")
    connection.close()


if __name__ == "__main__":
    main()
