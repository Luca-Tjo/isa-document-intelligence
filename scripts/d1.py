"""
Shared Cloudflare D1 client.

Every behaviour in this module was added because its absence broke a real run.
The chunk upload took six separate faults to get right, each hidden by the last,
and this exists so that knowledge is not copy-pasted into a third script.

  connection pooling  Every request opening a fresh TCP connection exhausts
                      Windows' supply of outbound ports over thousands of calls.
                      Uploads then run cleanly for a few hundred rows and fail at
                      a rising rate - 21,827 failures against 8,121 successes -
                      while any single request tested in isolation succeeds.

  retry with backoff  A run of 90,000 rows takes hours. The first attempt died at
                      12,547 with a connection reset.

  token renewal       Wrangler's OAuth token lasts about an hour, which is less
                      than a long upload. 7,503 rows were lost to this.

  split and retry     D1 rejects statements over roughly 100 KB. Sizing batches
                      by character count is a first approximation only; an
                      oversized batch is halved and retried until it fits.

  error reporting     Printing capped by failure COUNT meant a run that failed
                      21,827 times printed nothing after two dozen lines, leaving
                      no way to see the cause. Each DISTINCT message prints once,
                      however often it occurs.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent

ACCOUNT_ID = "d1b286247e1aab2ef2317504e0b4fbb2"
DATABASE_ID = "17d79331-c153-42e5-8cc1-acd86887c34d"

CONFIG_PATHS = [
    Path.home() / "AppData" / "Roaming" / "xdg.config" / ".wrangler" / "config" / "default.toml",
    Path.home() / ".wrangler" / "config" / "default.toml",
]

# One pooled, keep-alive connection for the whole run.
SESSION = requests.Session()
SESSION.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=4, pool_maxsize=4, max_retries=0))

_token: str | None = None


def refresh_token() -> str:
    """Running wrangler renews its short-lived OAuth token on disk."""
    global _token
    try:
        subprocess.run(["npx.cmd", "wrangler", "whoami"], cwd=ROOT,
                       capture_output=True, timeout=120, check=False)
    except Exception:  # noqa: BLE001
        pass
    for path in CONFIG_PATHS:
        try:
            match = re.search(r'oauth_token\s*=\s*"([^"]+)"',
                              path.read_text(encoding="utf-8"))
            if match:
                _token = match.group(1)
                return _token
        except OSError:
            continue
    sys.exit("No wrangler token. Run: npx.cmd wrangler login")


def token() -> str:
    return _token if _token else refresh_token()


def query(sql: str, params: list | None = None) -> dict:
    """Run one statement against D1, retrying transient faults."""
    url = (f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
           f"/d1/database/{DATABASE_ID}/query")
    for attempt in range(4):
        try:
            response = SESSION.post(
                url,
                headers={"Authorization": f"Bearer {token()}",
                         "Connection": "keep-alive"},
                json={"sql": sql, "params": params or []}, timeout=180)
            if response.status_code >= 500:
                raise requests.ConnectionError(f"HTTP {response.status_code}")

            payload = response.json()
            errors = str(payload.get("errors", ""))
            if not payload.get("success") and (
                    "Authentication" in errors or "not authorized" in errors):
                refresh_token()
                continue
            return payload
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 3:
                return {"success": False,
                        "errors": [{"message": "connection failed"}]}
            time.sleep(2 ** attempt)
    return {"success": False, "errors": [{"message": "unreachable"}]}


def scalar(sql: str):
    """Return the first column of the first row, or None."""
    result = query(sql)
    try:
        row = result["result"][0]["results"][0]
        return next(iter(row.values()))
    except Exception:  # noqa: BLE001
        return None


def escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def too_big(result: dict) -> bool:
    """True when D1 rejected a statement for length, rather than for anything
    else. Splitting helps only in that case."""
    message = str(result.get("errors", "")).upper()
    return "TOOBIG" in message or "TOO LARGE" in message


def insert_many(table: str, columns: list[str], rows: list[tuple],
                char_budget: int = 18_000, max_rows: int = 12,
                on_batch=None) -> tuple[int, int, set[str]]:
    """
    INSERT OR REPLACE many rows, sized into batches and split on rejection.

    Returns (inserted, failed, distinct error messages). `on_batch` is called
    with the rows of each successful batch, for recording progress.

    Batches are built as a work QUEUE, not by mutating a list while iterating
    it. Inserting halves into the list being iterated made index() match the
    wrong element and reprocess batches endlessly - 41,621 spurious failures.
    """
    column_list = ", ".join(columns)

    batches: list[list[tuple]] = []
    current: list[tuple] = []
    used = 0
    for row in rows:
        size = sum(len(str(v)) for v in row if v is not None) + 40
        if current and (len(current) >= max_rows or used + size > char_budget):
            batches.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        batches.append(current)

    inserted = failed = 0
    seen: set[str] = set()
    queue = list(reversed(batches))

    while queue:
        batch = queue.pop()
        values = ",".join(
            "(" + ",".join(escape(v) for v in row) + ")" for row in batch)
        result = query(
            f"INSERT OR REPLACE INTO {table} ({column_list}) VALUES {values}")

        if not result.get("success") and len(batch) > 1 and too_big(result):
            half = len(batch) // 2
            queue.append(batch[half:])
            queue.append(batch[:half])
            continue                     # retried, not done

        if result.get("success"):
            inserted += len(batch)
            if on_batch:
                on_batch(batch)
        else:
            failed += len(batch)
            message = str(result.get("errors"))[:140]
            seen.add(message)

    return inserted, failed, seen
