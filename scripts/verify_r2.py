"""
Verify that objects in R2 are byte-identical to what we downloaded.

Fetches a random sample back from R2, re-hashes the bytes and checks the digest
matches the object key. Since the key IS the SHA-256 of the contents, a match
proves the stored file is exactly what was downloaded — no truncation, no
corruption in transit.

Usage: python scripts/verify_r2.py [--sample 25]
"""

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from upload_to_r2 import BUCKET, load_credentials, make_client, object_key  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

MAGIC = {
    b"%PDF-": "PDF",
    b"PK\x03\x04": "OOXML (docx/xlsx/pptx)",
    b"\xd0\xcf\x11\xe0": "legacy Office (doc/xls)",
}


def sniff(head: bytes) -> str:
    for magic, name in MAGIC.items():
        if head.startswith(magic):
            return name
    return "unrecognised"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=25)
    args = parser.parse_args()

    connection = sqlite3.connect(f"file:{ROOT / 'data' / 'metadata.sqlite'}?mode=ro", uri=True)
    rows = connection.execute(
        "SELECT sha256, ext, bytes FROM blobs WHERE uploaded = 1 ORDER BY RANDOM() LIMIT ?",
        (args.sample,),
    ).fetchall()

    if not rows:
        sys.exit("No uploaded blobs to verify yet.")

    client = make_client(load_credentials())

    matched = mismatched = missing = 0
    types: dict[str, int] = {}

    for digest, ext, expected_size in rows:
        key = object_key(digest, ext)
        try:
            body = client.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        except Exception as error:  # noqa: BLE001
            missing += 1
            print(f"  MISSING {key}: {str(error)[:90]}")
            continue

        recomputed = hashlib.sha256(body).hexdigest()
        kind = sniff(body[:8])
        types[kind] = types.get(kind, 0) + 1

        if recomputed == digest and len(body) == expected_size:
            matched += 1
        else:
            mismatched += 1
            print(f"  MISMATCH {key}")
            print(f"    expected {expected_size:,} bytes / {digest[:16]}")
            print(f"    received {len(body):,} bytes / {recomputed[:16]}")

    print(f"\nVerified {len(rows)} random objects fetched back from R2:")
    print(f"  byte-identical : {matched}")
    print(f"  mismatched     : {mismatched}")
    print(f"  missing        : {missing}")
    print("\nFile types recognised from their contents:")
    for kind, count in sorted(types.items(), key=lambda kv: -kv[1]):
        print(f"  {kind:<28} {count}")

    if mismatched or missing:
        sys.exit(1)
    print("\nAll sampled objects match their fingerprints exactly.")


if __name__ == "__main__":
    main()
