"""Offline unit tests for scripts/setup-rehearsal-foundation.py."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "setup-rehearsal-foundation.py"
SPEC = importlib.util.spec_from_file_location("setup_rehearsal_foundation", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class SetupRehearsalFoundationTests(unittest.TestCase):
    def test_default_config_is_isolated_and_uses_standard_key(self):
        cfg = MOD.build_foundation_config(
            state_bucket="kurza-recovery-test-tf-state",
            backup_bucket="kurza-recovery-test-backups",
            account_id="154009488279",
            github_actions_role_name="kurza-recovery-test-github-actions-role",
            eso_reader_user_name="kurza-recovery-test-eso-reader",
        )
        self.assertEqual(cfg["parameter_prefix"], "/kurza-recovery-test")
        self.assertEqual(cfg["name_prefix"], "kurza-recovery-test")
        self.assertEqual(cfg["state_bucket_name"], "kurza-recovery-test-tf-state")
        self.assertEqual(MOD.FOUNDATION_DIR.name, "00-foundation")

    def test_refuses_production_buckets_roles_users_and_prefixes(self):
        with self.assertRaises((MOD.SetupError, MOD.ep.ProfileError)):
            MOD.build_foundation_config(
                state_bucket="kurza-infrastructure-tf-state",
                backup_bucket="kurza-recovery-test-backups",
                account_id="154009488279",
                github_actions_role_name="kurza-recovery-test-github-actions-role",
                eso_reader_user_name="kurza-recovery-test-eso-reader",
            )
        with self.assertRaises((MOD.SetupError, MOD.ep.ProfileError)):
            MOD.build_foundation_config(
                state_bucket="kurza-recovery-test-tf-state",
                backup_bucket="kurza-recovery-test-backups",
                account_id="154009488279",
                github_actions_role_name="kurza-infrastructure-github-actions-role",
                eso_reader_user_name="kurza-recovery-test-eso-reader",
            )
        with self.assertRaises(MOD.SetupError):
            MOD.build_foundation_config(
                state_bucket="kurza-recovery-test-tf-state",
                backup_bucket="kurza-recovery-test-backups",
                account_id="154009488279",
                github_actions_role_name="kurza-recovery-test-github-actions-role",
                eso_reader_user_name="kurza-infrastructure-eso-reader",
            )
        with self.assertRaises(MOD.SetupError):
            MOD.build_foundation_config(
                state_bucket="kurza-recovery-test-tf-state",
                backup_bucket="kurza-recovery-test-backups",
                account_id="154009488279",
                github_actions_role_name="kurza-recovery-test-github-actions-role",
                eso_reader_user_name="kurza-recovery-test-eso-reader",
                parameter_prefix="/kurza-infrastructure/sub",
            )

    def test_dry_run_exits_zero_and_mentions_only_foundation(self):
        self.assertEqual(MOD.main([]), 0)
        body = SCRIPT_PATH.read_text(encoding="utf-8").split('"""', 2)[2]
        self.assertNotIn("01-cluster", body)
        self.assertNotIn("02-bootstrap", body)
        self.assertNotIn("03-identity", body)
        self.assertNotIn("with a required reviewer gate", body)

    def test_apply_foundation_isolates_tf_data_dir_and_reconfigures(self):
        cfg = MOD.build_foundation_config(
            state_bucket="kurza-recovery-test-tf-state",
            backup_bucket="kurza-recovery-test-backups",
            account_id="154009488279",
            github_actions_role_name="kurza-recovery-test-github-actions-role",
            eso_reader_user_name="kurza-recovery-test-eso-reader",
        )
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("env")))
            if "state" in cmd and "list" in cmd:
                return type("R", (), {"returncode": 0, "stdout": ""})()
            return type("R", (), {"returncode": 0, "stdout": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "isolated-tf"
            with patch.object(MOD, "_run", side_effect=fake_run):
                MOD.apply_foundation(cfg, tf_data_dir=data_dir)
            self.assertEqual(len(calls), 4)
            init_cmd, init_env = calls[0]
            state_cmd, _ = calls[1]
            import_cmd, import_env = calls[2]
            apply_cmd, apply_env = calls[3]
            self.assertIn("-reconfigure", init_cmd)
            self.assertEqual(state_cmd[-2:], ["state", "list"])
            self.assertIn("import", import_cmd)
            self.assertEqual(import_cmd[-2:], ["aws_s3_bucket.state", "kurza-recovery-test-tf-state"])
            self.assertEqual(init_env["TF_DATA_DIR"], str(data_dir.resolve()))
            self.assertEqual(import_env["TF_DATA_DIR"], str(data_dir.resolve()))
            self.assertEqual(apply_env["TF_DATA_DIR"], str(data_dir.resolve()))
            self.assertIn("apply", apply_cmd)


if __name__ == "__main__":
    unittest.main()
