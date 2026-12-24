"""Offline unit tests for scripts/setup-rehearsal-foundation.py."""
from __future__ import annotations

import importlib.util
import json
import subprocess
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

    def _make_trust_doc(self, sub: str, *, operator: str = "StringEquals", aud: str = "sts.amazonaws.com") -> dict:
        return {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Principal": {"Federated": "arn:aws:iam::154009488279:oidc-provider/token.actions.githubusercontent.com"},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {"token.actions.githubusercontent.com:aud": aud},
                    operator: {"token.actions.githubusercontent.com:sub": sub},
                } if operator != "StringEquals" else {
                    "StringEquals": {
                        "token.actions.githubusercontent.com:aud": aud,
                        "token.actions.githubusercontent.com:sub": sub,
                    },
                },
            }],
        }

    def _make_state_policy_doc(self, bucket: str) -> dict:
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:GetBucketVersioning"],
                    "Resource": f"arn:aws:s3:::{bucket}",
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:GetObject", "s3:PutObject"],
                    "Resource": [
                        f"arn:aws:s3:::{bucket}/cluster/*",
                        f"arn:aws:s3:::{bucket}/bootstrap/*",
                        f"arn:aws:s3:::{bucket}/identity/*",
                        f"arn:aws:s3:::{bucket}/archive/*",
                    ],
                },
                {
                    "Effect": "Allow",
                    "Action": "s3:DeleteObject",
                    "Resource": f"arn:aws:s3:::{bucket}/*.tflock",
                },
            ],
        }

    def test_require_github_actions_role_validates_oidc_sub_and_state_policy(self):
        immutable_prefix = "repo:KurzaCationer@10160081/infrastructure@1424574917"
        expected_sub = f"{immutable_prefix}:environment:recovery-test"
        bucket = "kurza-recovery-test-tf-state"
        trust_doc = self._make_trust_doc(expected_sub)
        state_doc = self._make_state_policy_doc(bucket)

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"use_immutable_subject": True, "sub_claim_prefix": immutable_prefix}), ""
                )
            if cmd[:3] == ["aws", "iam", "get-role"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Role": {"AssumeRolePolicyDocument": trust_doc}}), ""
                )
            if cmd[:3] == ["aws", "iam", "list-attached-role-policies"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"AttachedPolicies": [{"PolicyArn": "arn:aws:iam::154009488279:policy/tf-state-access"}]}), ""
                )
            if cmd[:3] == ["aws", "iam", "get-policy"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Policy": {"DefaultVersionId": "v1"}}), ""
                )
            if cmd[:3] == ["aws", "iam", "get-policy-version"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"PolicyVersion": {"Document": state_doc}}), ""
                )
            if cmd[:3] == ["aws", "iam", "list-role-policies"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"PolicyNames": []}), "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with patch.object(MOD, "_run", side_effect=fake_run):
            MOD.require_github_actions_role(
                "kurza-recovery-test-github-actions-role",
                state_bucket=bucket,
            )

    def test_require_github_actions_role_surfaces_oidc_sub_and_policy_mismatches(self):
        immutable_prefix = "repo:KurzaCationer@10160081/infrastructure@1424574917"
        wrong_sub = "repo:KurzaCationer/infrastructure:environment:recovery-test"
        bucket = "kurza-recovery-test-tf-state"
        trust_doc = self._make_trust_doc(wrong_sub)

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"use_immutable_subject": True, "sub_claim_prefix": immutable_prefix}), ""
                )
            if cmd[:3] == ["aws", "iam", "get-role"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Role": {"AssumeRolePolicyDocument": trust_doc}}), ""
                )
            if cmd[:3] == ["aws", "iam", "list-attached-role-policies"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"AttachedPolicies": []}), "")
            if cmd[:3] == ["aws", "iam", "list-role-policies"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"PolicyNames": []}), "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with (
            patch.object(MOD, "_run", side_effect=fake_run),
            self.assertRaises(MOD.SetupError) as ctx,
        ):
            MOD.require_github_actions_role(
                "kurza-recovery-test-github-actions-role",
                state_bucket=bucket,
            )
        msg = str(ctx.exception)
        self.assertIn(f"{immutable_prefix}:environment:recovery-test", msg)
        self.assertIn("tf-state-access", msg)
        self.assertIn("s3:ListBucket", msg)

    def test_require_github_actions_role_accepts_inline_policy_and_stringlike_sub(self):
        bucket = "kurza-recovery-test-tf-state"
        trust_doc = self._make_trust_doc("repo:KurzaCationer/infrastructure:environment:recovery-test", operator="StringLike")
        state_doc = self._make_state_policy_doc(bucket)

        def fake_run(cmd, **kwargs):
            if cmd[:2] == ["gh", "api"]:
                return subprocess.CompletedProcess(cmd, 1, "", "offline")
            if cmd[:3] == ["aws", "iam", "get-role"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"Role": {"AssumeRolePolicyDocument": trust_doc}}), ""
                )
            if cmd[:3] == ["aws", "iam", "list-attached-role-policies"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"AttachedPolicies": []}), "")
            if cmd[:3] == ["aws", "iam", "list-role-policies"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"PolicyNames": ["tf-state-access"]}), "")
            if cmd[:3] == ["aws", "iam", "get-role-policy"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"PolicyDocument": state_doc}), "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with patch.object(MOD, "_run", side_effect=fake_run):
            MOD.require_github_actions_role(
                "kurza-recovery-test-github-actions-role",
                state_bucket=bucket,
            )


if __name__ == "__main__":
    unittest.main()
