"""
Upload downloaded blobs to Cloudflare R2.

STORAGE MODEL
-------------
Objects are named by the SHA-256 fingerprint of their contents:

    docs/a3/a3f2c9...pdf

Not by folder path. Folders, collections, threads and display labels live in
the database, so reorganising the structure later is an UPDATE rather than
thousands of file moves. Identical content is stored once.

Downloads still get proper filenames — the browser sets the download name from
the document's metadata, so a colleague saves "ISBA-27-C-4-en.pdf" regardless
of how it is stored internally.

CREDENTIALS
-----------
Needs an R2 API token (Cloudflare dashboard -> R2 -> Manage API tokens).
Set these in a .dev.vars file at the project root, which is gitignored:

    R2_ACCOUNT_ID=...
    R2_ACCESS_KEY_ID=...
    R2_SECRET_ACCESS_KEY=...

Usage:
    python scripts/upload_to_r2.py --check     # verify credentials only
    python scripts/upload_to_r2.py --limit 20  # small trial
    python scripts/upload_to_r2.py             # upload everything pending
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "metadata.sqlite"
BUCKET = "isa-documents"
PREFIX = "docs"
WORKERS = 8          # R2 is ours; parallelism here costs ISA nothing

CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain",
}


def load_credentials() -> dict:
    """Read credentials from .dev.vars or the environment."""
    values = {}
    dev_vars = ROOT / ".dev.vars"
    if dev_vars.exists():
        for line in dev_vars.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")

    for key in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        values.setdefault(key, os.environ.get(key, ""))

    missing = [k for k, v in values.items() if not v and k.startswith("R2_")]
    if missing:
        sys.exit(
            "Missing R2 credentials: " + ", ".join(missing) + "\n\n"
            "Create an R2 API token in the Cloudflare dashboard\n"
            "  (R2 -> Manage API tokens -> Create token, Object Read & Write)\n"
            "then put them in C:\\isa-docs\\.dev.vars:\n\n"
            "  R2_ACCOUNT_ID=d1b286247e1aab2ef2317504e0b4fbb2\n"
            "  R2_ACCESS_KEY_ID=...\n"
            "  R2_SECRET_ACCESS_KEY=...\n"
        )
    return values


def make_client(credentials: dict):
    return boto3.client(
        "s3",
        endpoint_url=f"https://{credentials['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=credentials["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=credentials["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(retries={"max_attempts": 5, "mode": "standard"},
                      max_pool_connections=WORKERS * 2),
    )


def object_key(digest: str, ext: str) -> str:
    """docs/a3/a3f2c9....pdf — the two-character shard keeps listings manageable."""
    suffix = f".{ext}" if ext else ""
    return f"{PREFIX}/{digest[:2]}/{digest}{suffix}"


def upload_one(client, digest: str, ext: str, local_path: str) -> tuple[str, bool, str | None]:
    path = ROOT / local_path
    if not path.exists():
        return digest, False, "local file missing"

    try:
        client.put_object(
            Bucket=BUCKET,
            Key=object_key(digest, ext),
            Body=path.read_bytes(),
            ContentType=CONTENT_TYPES.get(ext, mimetypes.guess_type(path.name)[0]
                                          or "application/octet-stream"),
            # Cheap integrity check: R2 stores this and we can verify later.
            Metadata={"sha256": digest},
        )
        return digest, True, None
    except ClientError as error:
        return digest, False, str(error)[:200]
    except Exception as error:  # noqa: BLE001
        return digest, False, str(error)[:200]


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload blobs to Cloudflare R2")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--check", action="store_true", help="verify credentials and exit")
    args = parser.parse_args()

    credentials = load_credentials()
    client = make_client(credentials)

    if args.check:
        try:
            client.head_bucket(Bucket=BUCKET)
            print(f"Credentials OK — bucket '{BUCKET}' is reachable.")
        except Exception as error:  # noqa: BLE001
            sys.exit(f"Could not reach bucket '{BUCKET}': {error}")
        return

    connection = sqlite3.connect(DB_PATH)
    pending = connection.execute(
        "SELECT sha256, ext, local_path FROM blobs WHERE uploaded = 0"
    ).fetchall()
    if args.limit:
        pending = pending[:args.limit]

    if not pending:
        total = connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
        print(f"Nothing pending — all {total:,} blobs already uploaded.")
        return

    size = sum((ROOT / p).stat().st_size for _, _, p in pending if (ROOT / p).exists())
    print(f"Uploading {len(pending):,} objects ({size/1e9:.2f} GB) to R2 bucket '{BUCKET}'")
    print(f"Keys are content fingerprints; structure stays in the database.\n")

    uploaded = failed = 0
    progress = tqdm(total=len(pending), unit="obj", ncols=84)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(upload_one, client, d, e, p): d
                   for d, e, p in pending}
        for future in as_completed(futures):
            digest, success, error = future.result()
            if success:
                connection.execute("UPDATE blobs SET uploaded = 1 WHERE sha256 = ?", (digest,))
                uploaded += 1
            else:
                failed += 1
                tqdm.write(f"  FAILED {digest[:12]}: {error}")
            if uploaded % 100 == 0:
                connection.commit()
            progress.update(1)
            progress.set_postfix(ok=uploaded, fail=failed, refresh=False)

    connection.commit()
    progress.close()

    remaining = connection.execute("SELECT COUNT(*) FROM blobs WHERE uploaded = 0").fetchone()[0]
    print(f"\nUploaded {uploaded:,}  |  failed {failed:,}  |  still pending {remaining:,}")
    connection.close()


if __name__ == "__main__":
    main()
