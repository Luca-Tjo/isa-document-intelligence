"""
Download the ISA corpus, deduplicating by content as it goes.

WHY CONTENT HASHING
-------------------
Files are stored under a SHA-256 fingerprint of their contents rather than a
folder path. Two consequences:

  1. Identical content is stored once. Roughly 5,000 of the 24,458 rows are
     duplicates (WordPress re-uploads, the same PDF linked from several pages).
  2. Reorganising folders later costs nothing. Structure lives in the database,
     so a restructure is an UPDATE, not 24,458 file moves.

The document's real name is never lost — it lives in the `classified` table and
is what the browser, citations and downloads all use.

BEING KIND TO THE ISA SERVER
----------------------------
isa.org.jm is a live production site. This script is strictly sequential, waits
between requests, slows down if the server does, honours Retry-After, and stands
down entirely if the server stops responding healthily. Progress is saved after
every file, so it can be stopped and resumed freely.

Usage:
    python scripts/download_corpus.py                # download everything
    python scripts/download_corpus.py --limit 50     # try a small batch first
    python scripts/download_corpus.py --status       # progress report
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
import time
from pathlib import Path

import requests
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"
STORE = ROOT / "data" / "downloads"

BASE_DELAY = 0.5            # seconds between requests (~2/sec)
MAX_DELAY = 10.0
SLOW_RESPONSE = 5.0         # a large PDF legitimately takes a while
CONSECUTIVE_ERROR_LIMIT = 5
RECOVERY_PAUSE = 60
MAX_RECOVERIES = 3
TIMEOUT = 120               # some documents are 30 MB
CHUNK = 64 * 1024

session = requests.Session()
session.headers.update({
    "User-Agent": "ISA-Document-Intelligence/1.0 (internal ISA tool; contact ltjossem@isa.org.jm)"
})


class ServerDistress(RuntimeError):
    """The ISA server is not responding healthily — stop rather than add load."""


class Throttle:
    def __init__(self) -> None:
        self.delay = BASE_DELAY
        self.consecutive_errors = 0
        self.recoveries = 0
        self.backoffs = 0

    def wait(self) -> None:
        time.sleep(self.delay)

    def record_success(self, elapsed: float) -> None:
        self.consecutive_errors = 0
        if elapsed > SLOW_RESPONSE:
            self.delay = min(self.delay * 1.5, MAX_DELAY)
            self.backoffs += 1
        elif self.delay > BASE_DELAY:
            self.delay = max(BASE_DELAY, self.delay * 0.9)

    def record_error(self, retry_after: float | None = None) -> None:
        self.consecutive_errors += 1
        self.backoffs += 1
        if self.consecutive_errors >= CONSECUTIVE_ERROR_LIMIT:
            self._recover()
            return
        if retry_after:
            time.sleep(min(retry_after, 120))
        self.delay = min(self.delay * 2, MAX_DELAY)

    def _health_check(self) -> bool:
        try:
            response = session.get("https://isa.org.jm/wp-json/wp/v2/documents",
                                   params={"per_page": 1}, timeout=30)
            return response.status_code == 200
        except Exception:
            return False

    def _recover(self) -> None:
        self.recoveries += 1
        if self.recoveries > MAX_RECOVERIES:
            raise ServerDistress(
                f"Stopped after {MAX_RECOVERIES} recovery attempts. Progress is "
                "saved — re-run later to resume.")
        tqdm.write(f"  {self.consecutive_errors} failures in a row — pausing "
                   f"{RECOVERY_PAUSE}s to check the server "
                   f"(recovery {self.recoveries}/{MAX_RECOVERIES})")
        time.sleep(RECOVERY_PAUSE)
        if not self._health_check():
            raise ServerDistress(
                "Server not responding healthily after standing down. Stopped. "
                "Progress is saved — re-run later to resume.")
        self.consecutive_errors = 0
        self.delay = min(max(self.delay * 2, BASE_DELAY * 2), MAX_DELAY)
        tqdm.write(f"  Server healthy again. Resuming at {self.delay:.1f}s between files.")


throttle = Throttle()


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS downloads (
            row_key    INTEGER PRIMARY KEY,
            url        TEXT NOT NULL,
            sha256     TEXT,
            bytes      INTEGER,
            status     TEXT NOT NULL,      -- ok | failed | skipped
            error      TEXT,
            fetched_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_dl_sha ON downloads(sha256);
        CREATE INDEX IF NOT EXISTS idx_dl_status ON downloads(status);

        -- One row per unique piece of content. This is what gets uploaded to
        -- R2; many `downloads` rows can point at the same blob.
        CREATE TABLE IF NOT EXISTS blobs (
            sha256     TEXT PRIMARY KEY,
            bytes      INTEGER NOT NULL,
            ext        TEXT,
            local_path TEXT NOT NULL,
            uploaded   INTEGER NOT NULL DEFAULT 0
        );
    """)
    connection.commit()


def blob_path(digest: str, ext: str) -> Path:
    return STORE / digest[:2] / f"{digest}.{(ext or 'bin').lower()}"


# Transient network faults worth retrying. These are almost always local —
# DNS lookups failing under rapid connection churn, or a connection dropped
# mid-transfer — rather than anything wrong at the ISA end.
TRANSIENT_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.Timeout,
)
NETWORK_RETRIES = 3


def download_one(url: str, ext: str) -> tuple[str, int, Path]:
    """
    Stream a file to disk, hashing as it goes. Returns (sha256, size, path).

    Retries transient network faults with a short backoff before giving up, so
    a momentary DNS failure does not discard an otherwise fine download.
    """
    last_error: Exception | None = None
    for attempt in range(NETWORK_RETRIES):
        try:
            return _fetch(url, ext)
        except TRANSIENT_ERRORS as error:
            last_error = error
            if attempt < NETWORK_RETRIES - 1:
                time.sleep(2 ** attempt)     # 1s, 2s
    raise last_error if last_error else RuntimeError("download failed")


def _fetch(url: str, ext: str) -> tuple[str, int, Path]:
    started = time.monotonic()
    response = session.get(url, timeout=TIMEOUT, stream=True)

    if response.status_code == 429 or response.status_code >= 500:
        retry_after = response.headers.get("Retry-After")
        throttle.record_error(float(retry_after) if retry_after and retry_after.isdigit() else None)
        raise requests.HTTPError(f"HTTP {response.status_code}")

    response.raise_for_status()

    temporary = STORE / f".part-{abs(hash(url))}"
    temporary.parent.mkdir(parents=True, exist_ok=True)

    digest = hashlib.sha256()
    size = 0
    with temporary.open("wb") as handle:
        for chunk in response.iter_content(CHUNK):
            if chunk:
                handle.write(chunk)
                digest.update(chunk)
                size += len(chunk)

    throttle.record_success(time.monotonic() - started)

    checksum = digest.hexdigest()
    final = blob_path(checksum, ext)
    final.parent.mkdir(parents=True, exist_ok=True)

    if final.exists():
        temporary.unlink()          # identical content already stored
    else:
        temporary.replace(final)

    return checksum, size, final


def run(connection: sqlite3.Connection, limit: int | None) -> None:
    pending = connection.execute("""
        SELECT c.row_key, c.url, c.ext, c.bytes
        FROM classified c
        LEFT JOIN downloads d ON d.row_key = c.row_key
        WHERE c.folder != '_Excluded'
          AND (d.status IS NULL OR d.status = 'failed')
        ORDER BY c.bytes
    """).fetchall()

    if limit:
        pending = pending[:limit]

    if not pending:
        print("Nothing to download — everything is already fetched.")
        return

    expected_bytes = sum(r[3] or 0 for r in pending)
    hours = len(pending) * (BASE_DELAY + 0.35) / 3600
    print(f"{len(pending):,} files to fetch  (~{expected_bytes/1e9:.1f} GB, roughly {hours:.1f} h)")
    print(f"Sequential, {1/BASE_DELAY:.0f} request/sec, easing off automatically if the server slows.\n")

    ok = failed = deduped = 0
    progress = tqdm(pending, unit="file", ncols=88)

    for row_key, url, ext, _ in progress:
        try:
            checksum, size, path = download_one(url, ext)

            already = connection.execute(
                "SELECT 1 FROM blobs WHERE sha256 = ?", (checksum,)).fetchone()
            if already:
                deduped += 1
            else:
                connection.execute(
                    "INSERT INTO blobs (sha256, bytes, ext, local_path) VALUES (?,?,?,?)",
                    (checksum, size, (ext or "").lower(), str(path.relative_to(ROOT))))

            connection.execute("""
                INSERT OR REPLACE INTO downloads
                (row_key, url, sha256, bytes, status, error, fetched_at)
                VALUES (?,?,?,?,'ok',NULL,datetime('now'))""",
                (row_key, url, checksum, size))
            ok += 1

        except ServerDistress:
            connection.commit()
            raise
        except Exception as error:
            connection.execute("""
                INSERT OR REPLACE INTO downloads
                (row_key, url, sha256, bytes, status, error, fetched_at)
                VALUES (?,?,NULL,NULL,'failed',?,datetime('now'))""",
                (row_key, url, str(error)[:200]))
            failed += 1

        connection.commit()
        progress.set_postfix(ok=ok, dup=deduped, fail=failed, refresh=False)
        throttle.wait()

    progress.close()
    print(f"\nFetched {ok:,}  |  duplicates collapsed {deduped:,}  |  failed {failed:,}")
    if throttle.backoffs:
        print(f"Eased off {throttle.backoffs} time(s); final pace {throttle.delay:.1f}s.")


def status(connection: sqlite3.Connection) -> None:
    total = connection.execute(
        "SELECT COUNT(*) FROM classified WHERE folder != '_Excluded'").fetchone()[0]
    done = connection.execute("SELECT COUNT(*) FROM downloads WHERE status='ok'").fetchone()[0]
    failed = connection.execute("SELECT COUNT(*) FROM downloads WHERE status='failed'").fetchone()[0]
    blobs, stored = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM blobs").fetchone()

    print(f"Files fetched      {done:,} / {total:,}   ({100*done/max(total,1):.1f}%)")
    print(f"Failed             {failed:,}")
    print(f"Unique blobs       {blobs:,}")
    print(f"Stored on disk     {stored/1e9:.2f} GB")
    if done:
        saved = done - blobs
        print(f"Duplicates avoided {saved:,}  ({100*saved/done:.1f}% of fetched files)")
    if failed:
        print("\nMost common failures:")
        for error, count in connection.execute("""
            SELECT substr(error,1,60), COUNT(*) FROM downloads WHERE status='failed'
            GROUP BY 1 ORDER BY 2 DESC LIMIT 5"""):
            print(f"  {count:>4}  {error}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download the ISA corpus")
    parser.add_argument("--limit", type=int, help="stop after N files (for testing)")
    parser.add_argument("--status", action="store_true", help="show progress and exit")
    args = parser.parse_args()

    STORE.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    init_db(connection)

    if args.status:
        status(connection)
    else:
        try:
            run(connection, args.limit)
        except ServerDistress as error:
            print(f"\n*** STOPPED FOR THE SERVER'S SAKE ***\n{error}\n")
            status(connection)
            connection.close()
            sys.exit(2)
        except KeyboardInterrupt:
            print("\nInterrupted — progress saved. Re-run to resume.\n")
            status(connection)
            connection.close()
            sys.exit(130)
        status(connection)

    connection.close()


if __name__ == "__main__":
    main()
