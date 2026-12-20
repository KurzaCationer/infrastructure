"""Unit tests for scripts/rotate-secret.py."""
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rotate-secret.py"
SPEC = spec_from_file_location("rotate_secret", SCRIPT)
assert SPEC and SPEC.loader
rotate_secret = module_from_spec(SPEC)
SPEC.loader.exec_module(rotate_secret)


class RotateSecretTests(unittest.TestCase):
    def test_refuses_pocket_id_encryption_key(self):
        with self.assertRaisesRegex(SystemExit, "Refusing to rotate pocket-id-encryption-key"):
            rotate_secret.rotate_ssm_secret("pocket-id-encryption-key", "eu-central-1")

    def test_rotate_ssm_secret_writes_via_temp_file_without_printing_value(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            cli_json = next(a for a in cmd if a.startswith("file://")).removeprefix("file://")
            captured.update(json.loads(Path(cli_json).read_text(encoding="utf-8")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out = io.StringIO()
        with (
            patch.object(rotate_secret, "require_account"),
            patch.object(rotate_secret.subprocess, "run", side_effect=fake_run),
            patch.object(rotate_secret.sys, "stdin", io.StringIO("super-secret-value\n")),
            patch("sys.stdout", out),
        ):
            rotate_secret.rotate_ssm_secret("cf-waf-token", "eu-central-1", from_stdin=True)

        self.assertEqual(captured["Name"], "/kurza-infrastructure/provisioning/cf-waf-token")
        self.assertEqual(captured["Value"], "super-secret-value")
        self.assertEqual(captured["Type"], "SecureString")
        self.assertEqual(captured["Tier"], "Standard")
        self.assertTrue(captured["Overwrite"])
        self.assertNotIn("super-secret-value", out.getvalue())

    def test_rotate_eso_key_creates_updates_secrets_and_bumps_revision(self):
        calls = []

        def fake_output(cmd, **kwargs):
            calls.append(("out", cmd))
            if "list-access-keys" in cmd:
                return json.dumps({"AccessKeyMetadata": [{"AccessKeyId": "AKIAOLDKEY1234567890"}]})
            if "create-access-key" in cmd:
                return json.dumps({"AccessKey": {"AccessKeyId": "AKIANEWKEY0987654321", "SecretAccessKey": "new-secret"}})
            raise AssertionError(cmd)

        def fake_run(cmd, **kwargs):
            calls.append(("run", cmd, kwargs.get("input")))
            if "variable" in cmd and "get" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "1\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        out = io.StringIO()
        with (
            patch.object(rotate_secret, "require_account"),
            patch.object(rotate_secret.subprocess, "check_output", side_effect=fake_output),
            patch.object(rotate_secret.subprocess, "run", side_effect=fake_run),
            patch("sys.stdout", out),
        ):
            rotate_secret.rotate_eso_key("KurzaCationer/infrastructure")

        self.assertIn("...4321", out.getvalue())
        self.assertIn("to 2", out.getvalue())
        self.assertIn("--prune AKIAOLDKEY1234567890", out.getvalue())
        self.assertNotIn("new-secret", out.getvalue())
        self.assertNotIn("AKIANEWKEY0987654321", out.getvalue())

    def test_prune_refuses_last_remaining_key(self):
        with (
            patch.object(rotate_secret, "require_account"),
            patch.object(
                rotate_secret.subprocess,
                "check_output",
                return_value=json.dumps({"AccessKeyMetadata": [{"AccessKeyId": "AKIAONLYKEY123456789"}]}),
            ),
            self.assertRaisesRegex(SystemExit, "only access key"),
        ):
            rotate_secret.rotate_eso_key("KurzaCationer/infrastructure", prune_old="AKIAONLYKEY123456789")


if __name__ == "__main__":
    unittest.main()
