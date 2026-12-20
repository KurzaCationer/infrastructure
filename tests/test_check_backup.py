"""Unit tests for .github/scripts/check_backup.py."""

from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch

import check_backup


class CheckBackupTests(unittest.TestCase):
    def test_freshness_accepts_recent_archive_and_ignores_other_keys(self):
        now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
        contents = [
            {"Key": "pocket-id/README.txt", "LastModified": now.isoformat(), "Size": 50},
            {"Key": "pocket-id/old.tar.gz.age", "LastModified": (now - timedelta(hours=40)).isoformat(), "Size": 4096},
            {"Key": "pocket-id/new.tar.gz.age", "LastModified": (now - timedelta(hours=6)).isoformat(), "Size": 4096},
        ]
        check_backup.check_freshness(contents, now=now)

    def test_freshness_rejects_missing_small_or_stale_backup(self):
        now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
        with patch.dict(os.environ, BACKUP_BUCKET="backups"):
            with self.assertRaisesRegex(SystemExit, "No Pocket ID backup"):
                check_backup.check_freshness([], now=now)
            with self.assertRaisesRegex(SystemExit, "small"):
                check_backup.check_freshness(
                    [{"Key": "pocket-id/a.tar.gz.age", "LastModified": now.isoformat(), "Size": 10}],
                    now=now,
                )
            with self.assertRaisesRegex(SystemExit, "stale"):
                check_backup.check_freshness(
                    [{"Key": "pocket-id/a.tar.gz.age", "LastModified": (now - timedelta(hours=27)).isoformat(), "Size": 4096}],
                    now=now,
                )

    def test_skips_when_deployment_disabled(self):
        with (patch.object(check_backup.lifecycle, "read", return_value="disabled"),
              patch.object(check_backup.subprocess, "check_output", side_effect=AssertionError)):
            self.assertEqual(check_backup.main(), 0)


if __name__ == "__main__":
    unittest.main()
