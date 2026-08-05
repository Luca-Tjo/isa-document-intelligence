"""
Test the guard against silently marking incomplete harvests as done.

THE BUG THIS PROVES IS FIXED
----------------------------
harvest_post_list originally treated a failed request identically to reaching
the end of the results:

    data, headers = get_json(...)
    if not data:
        break              # network blip looks exactly like "no more results"
    ...
    mark_done(f"list:{post_type}")   # then recorded as fully harvested

A single failed request mid-pagination would silently truncate a post type,
mark it complete, and never retry it.

This test simulates exactly that: the API reports 250 entries, page 1 succeeds,
and every later request fails. The post type must NOT be marked done.

Run: python scripts/test_completion_guard.py
"""

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harvest_metadata as hm


def make_fake_api(total: int, fail_from_page: int):
    """API that reports `total` entries but fails from `fail_from_page` onwards."""
    headers = {"X-WP-Total": str(total), "X-WP-TotalPages": str((total + 99) // 100)}

    def fake_get_json(url, params=None):
        params = params or {}
        if params.get("per_page") == 1:
            return [{"id": 1, "title": {"rendered": "probe"}}], headers

        page = params.get("page", 1)
        if page >= fail_from_page:
            return None, None          # simulate a failed request

        return [
            {"id": (page - 1) * 100 + i, "title": {"rendered": f"doc {i}"},
             "slug": f"d{i}", "link": f"https://example.test/{i}",
             "content": {"rendered": ""}, "date": "2026-01-01"}
            for i in range(100)
        ], headers

    return fake_get_json


def run_case(name, total, fail_from_page, expect_done):
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.sqlite"
        connection = sqlite3.connect(db_path)
        hm.init_db(connection)

        original_get_json = hm.get_json
        original_wait = hm.throttle.wait
        hm.get_json = make_fake_api(total, fail_from_page)
        hm.throttle.wait = lambda: None          # no delays in tests
        try:
            hm.harvest_post_list(connection, "documents")
        finally:
            hm.get_json = original_get_json
            hm.throttle.wait = original_wait

        done = hm.is_done(connection, "list:documents")
        stored = connection.execute("SELECT COUNT(*) FROM cms_posts").fetchone()[0]
        connection.close()

    ok = done == expect_done
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    print(f"         API reported {total}, stored {stored}, "
          f"marked done = {done} (expected {expect_done})")
    return ok


def main() -> None:
    print("Testing the completion guard:\n")
    results = [
        run_case(
            "Failure mid-pagination must NOT be marked complete",
            total=250, fail_from_page=2, expect_done=False,
        ),
        run_case(
            "A clean full harvest IS marked complete",
            total=200, fail_from_page=99, expect_done=True,
        ),
    ]
    print()
    if all(results):
        print("All checks passed — incomplete harvests are left for retry.")
    else:
        print("FAILURES — the guard is not working.")
        sys.exit(1)


if __name__ == "__main__":
    main()
