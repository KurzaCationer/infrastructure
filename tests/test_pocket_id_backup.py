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

    def test_recipient_encryption_and_header_check(self):
        bundle = self.tmp / "bundle.tar.gz"
        bundle.write_bytes(b"bundle")
        target = self.tmp / "out.tar.gz.age"
        recipient = "age1pq1" + "q" * 64

        def fake_encrypt(cmd, **kwargs):
            target.write_bytes(b"age-encryption.org/v1\npayload")
            return contextlib.nullcontext() and type("P", (), {"returncode": 0})()

        with patch.object(backup_mod.subprocess, "run", side_effect=fake_encrypt) as run:
            backup_mod.encrypt_with_age(bundle, target, recipient=recipient)
        self.assertEqual(run.call_args.args[0], ["age", "-r", recipient, "-o", str(target), str(bundle)])
        backup_mod.verify_age_header(target)

        bad = self.tmp / "bad.tar.gz.age"
        bad.write_bytes(b"not-age")
        with self.assertRaisesRegex(backup_mod.BackupError, "age header"):
            backup_mod.verify_age_header(bad)
        with self.assertRaisesRegex(backup_mod.BackupError, "Invalid age public recipient"):
            backup_mod.encrypt_with_age(bundle, target, recipient="AGE-SECRET-KEY-1BAD")

    def test_parse_args_ci_validation(self):
        parsed = backup_mod.parse_args([
            "--recipient", "age1qqqq", "--no-maintenance-pause",
            "--bootstrap-state", "b.json", "--identity-state", "i.json",
        ])
        self.assertTrue(parsed.no_maintenance_pause)
        self.assertEqual(parsed.recipient, "age1qqqq")
        with self.assertRaises(SystemExit):
            backup_mod.parse_args(["--bootstrap-state", "b.json"])
        with self.assertRaises(SystemExit):
            backup_mod.parse_args(["--recipient", "invalid"])


if __name__ == "__main__":
    unittest.main()
