"""Check that the newest encrypted Pocket ID backup in S3 meets the 24h RPO window."""

from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys

import lifecycle

PREFIX = "pocket-id/"
SUFFIX = ".tar.gz.age"
MAX_AGE_HOURS = 26
MIN_SIZE_BYTES = 1024


def latest_backup(contents):
    backups = [
        item for item in contents
        if isinstance(item, dict) and str(item.get("Key", "")).endswith(SUFFIX)
    ]
    if not backups:
        return None
    return max(backups, key=lambda item: datetime.fromisoformat(item["LastModified"]))


def check_freshness(contents, now=None, *, max_age_hours=MAX_AGE_HOURS, min_size_bytes=MIN_SIZE_BYTES):
    current = now or datetime.now(timezone.utc)
    newest = latest_backup(contents)
    if newest is None:
        sys.exit(f"No Pocket ID backup objects found under s3://{os.environ['BACKUP_BUCKET']}/{PREFIX}")
    modified = datetime.fromisoformat(newest["LastModified"])
    size = int(newest.get("Size", 0))
    if size < min_size_bytes:
        sys.exit(f"Newest Pocket ID backup {newest['Key']} is unexpectedly small ({size} bytes).")
    age = current - modified
    if age > timedelta(hours=max_age_hours):
        hours = age.total_seconds() / 3600
        sys.exit(
            f"Newest Pocket ID backup {newest['Key']} is stale ({hours:.1f}h old, limit {max_age_hours}h)."
        )
    print(
        f"Latest backup OK: {newest['Key']} ({size:,} bytes, {age.total_seconds() / 3600:.1f}h old)"
    )


def main():
    status = lifecycle.read()
    if status != "enabled":
        message = f"Skipping backup freshness check while deployment status is {status}."
        print(message)
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary and status.startswith("maintenance:"):
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(f"> [!WARNING]\n> {message}\n")
        return 0
    raw = subprocess.check_output(
        [
            "aws", "s3api", "list-objects-v2",
            "--bucket", os.environ["BACKUP_BUCKET"],
            "--prefix", PREFIX,
            "--output", "json",
        ],
        text=True,
    )
    listing = json.loads(raw)
    if listing.get("IsTruncated"):
        sys.exit("Backup bucket listing truncated; review retention rules.")
    check_freshness(listing.get("Contents", []))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
