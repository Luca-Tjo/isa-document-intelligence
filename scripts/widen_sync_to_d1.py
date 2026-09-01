"""
Upload the widened-scope passages to D1 for the 2026-08-31 A/B test.

Target = every chunk whose sha256 belongs to a `classified` row with
`widen_ok = 1` — no `chatbot_eligible` requirement, unlike the narrow
configuration. See widen_test_2026_08_31.py for what that column means and why
it exists as a separate column rather than overwriting the narrow one.

Reuses the same never-trust-local-bookkeeping method as
verify_d1_matches_target.py: pull every chunk_id actually live in D1 right now
and diff against the target, rather than assuming from local state.

Usage:
    python scripts/widen_sync_to_d1.py --plan
    python scripts/widen_sync_to_d1.py --apply
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parent))
import d1

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "metadata.sqlite"
PAGE = 10_000
BATCH = 200
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    text = CONTROL_CHARS.sub("", str(value))
    return "'" + text.replace("'", "''") + "'"


def live_chunk_ids() -> set[str]:
    found: set[str] = set()
    last = ""
    while True:
        result = d1.query(
            "SELECT chunk_id FROM chunks WHERE chunk_id > ? ORDER BY chunk_id LIMIT ?",
            [last, PAGE])
        rows = result["result"][0]["results"]
        if not rows:
            return found
        for row in rows:
            found.add(row["chunk_id"])
        last = rows[-1]["chunk_id"]
        print(f"  read {len(found):,} live chunk_ids...", end="\r", flush=True)


def widened_target(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("""
        SELECT ch.chunk_id FROM chunks ch
        WHERE EXISTS (
            SELECT 1 FROM downloads d
            JOIN classified cl ON cl.row_key = d.row_key
            WHERE d.sha256 = ch.sha256 AND cl.widen_ok = 1)
    """)}


def full_rows(connection: sqlite3.Connection, chunk_ids: list[str]) -> list[tuple]:
    """
    Everything the D1 `chunks` table needs, tier included.

    Resolved in batches — SQLite's own variable limit (32,766 on this build)
    rejects a single IN-clause built from all ~64,000 ids at once.
    """
    rows: list[tuple] = []
    step = 900
    for start in range(0, len(chunk_ids), step):
        batch = chunk_ids[start:start + step]
        placeholders = ",".join("?" * len(batch))
        rows.extend(connection.execute(f"""
            SELECT ch.chunk_id, d.sha256, ch.page_no, cl.display_label, cl.canonical_code,
                   cl.folder, cl.language, cl.publication_date, ch.text, cl.tier
            FROM chunks ch
            JOIN downloads d ON d.sha256 = ch.sha256
            JOIN classified cl ON cl.row_key = d.row_key
            WHERE ch.chunk_id IN ({placeholders})
            GROUP BY ch.chunk_id
        """, batch).fetchall())
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    connection = sqlite3.connect(DB, timeout=60)
    target = widened_target(connection)
    print(f"widened target: {len(target):,} passages")

    d1.refresh_token()
    live = live_chunk_ids()
    print(f"live in D1     : {len(live):,}        ")

    missing = sorted(target - live)
    surplus = sorted(live - target)
    print(f"\nmissing (to upload): {len(missing):,}")
    print(f"surplus (would need purging if narrowing back): {len(surplus):,}")

    if not args.apply:
        print("\nReport only. Re-run with --apply.")
        connection.close()
        return

    if not missing:
        print("\nNothing to upload.")
        connection.close()
        return

    print(f"\nresolving {len(missing):,} chunk_ids to full rows...")
    rows = full_rows(connection, missing)
    print(f"resolved {len(rows):,} of {len(missing):,}")

    sent = failed = 0
    seen_errors: set[str] = set()
    queue = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)][::-1]
    progress = tqdm(total=len(rows), unit="row", ncols=80)
    while queue:
        batch = queue.pop()
        values = ",".join(
            "(" + ",".join(escape(v) for v in (
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8][:3000], r[9])) + ")"
            for r in batch)
        result = d1.query(
            "INSERT OR REPLACE INTO chunks "
            "(chunk_id, doc, page, label, code, folder, language, pubdate, text, tier) "
            f"VALUES {values}")

        if not result.get("success") and len(batch) > 1 and d1.too_big(result):
            half = len(batch) // 2
            queue.append(batch[half:])
            queue.append(batch[:half])
            continue

        if result.get("success"):
            fts = ",".join(
                "(" + escape(r[0]) + "," + escape(r[8][:3000]) + ")" for r in batch)
            ids = ",".join(escape(r[0]) for r in batch)
            d1.query(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ids})")
            d1.query(f"INSERT INTO chunks_fts (chunk_id, text) VALUES {fts}")
            sent += len(batch)
        else:
            failed += len(batch)
            message = str(result.get("errors"))[:160]
            if message not in seen_errors:
                seen_errors.add(message)
                tqdm.write(f"  {message}")

        progress.update(len(batch))
        progress.set_postfix(ok=sent, fail=failed, refresh=False)
    progress.close()

    print(f"\nUploaded {sent:,}  |  failed {failed:,}")
    print("Re-run --plan to verify.")
    connection.close()


if __name__ == "__main__":
    main()
