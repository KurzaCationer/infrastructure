"""Unit tests for scripts/backup-pocket-id.py."""

import contextlib
import unittest
from unittest.mock import patch

from pocket_fixtures import PocketTestCase, backup_mod, fake_age

TIMESTAMP = "20261217T040000Z"


class BackupScriptTests(PocketTestCase):
    def test_resolve_output_path(self):
        out = backup_mod.resolve_output_path(str(self.tmp), TIMESTAMP)
        self.assertEqual(out, (self.tmp / f"pocket-id-backup-{TIMESTAMP}.tar.gz.age").resolve())
        out.write_bytes(b"existing")
        with self.assertRaisesRegex(backup_mod.BackupError, "already exists"):
            backup_mod.resolve_output_path(str(out), TIMESTAMP)
        (self.tmp / "repo" / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(backup_mod.BackupError, "Git repository"):
            backup_mod.resolve_output_path(str(self.tmp / "repo" / "nested" / "b.tar.gz.age"), TIMESTAMP)

    def test_verify_encrypted_backup(self):
        age_file, manifest = self.make_bundle()
        wrong_image = {**manifest, "pocket_id_image": "ghcr.io/pocket-id/pocket-id:v9.9.9"}
        cases = (
            ("retries once", 1, manifest, None, 2),
            ("gives up", 3, manifest, "Could not decrypt", 3),
            ("manifest mismatch", 0, wrong_image, "manifest", 1),
        )
        for label, failures, expected_manifest, error, age_calls in cases:
            expect = self.assertRaisesRegex(backup_mod.BackupError, error) if error else contextlib.nullcontext()
            with (
                self.subTest(case=label),
                patch.object(backup_mod.subprocess, "run", side_effect=fake_age(fail_first=failures)) as age,
                expect,
            ):
                backup_mod.verify_encrypted_backup(age_file, expected_manifest, self.tmp / label.replace(" ", "-"))
            self.assertEqual(age.call_count, age_calls)


if __name__ == "__main__":
    unittest.main()
