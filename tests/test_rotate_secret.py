"""Unit tests for scripts/rotate-secret.py."""
import io
import json
import subprocess
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rotate-secret.py"
SPEC = spec_from_file_location("rotate_secret", SCRIPT)
assert SPEC and SPEC.loader
rotate_secret = module_from_spec(SPEC)
SPEC.loader.exec_module(rotate_secret)

ACCT_PRIMARY = "a" * 32
ACCT_MELANIE = "b" * 32
ZONE_KURZA = "1" * 32
ZONE_DYLANNAS = "2" * 32
ZONE_MELANIE = "3" * 32


class RotateSecretTests(unittest.TestCase):
    def test_refuses_pocket_id_encryption_key(self):
        with self.assertRaisesRegex(SystemExit, "Refusing to rotate pocket-id-encryption-key"):
            rotate_secret.rotate_ssm_secret("pocket-id-encryption-key", "eu-central-1")

    def test_no_args_prints_target_table(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            rotate_secret.main([])
        text = out.getvalue()
        for target in rotate_secret.ALL_KNOWN_TARGETS:
            self.assertIn(target, text)
        self.assertIn("tailscale-operator-client-secret", text)
        self.assertIn("Rotatable credentials:", text)

    def test_multiple_targets_reject_prune_and_from_stdin(self):
        with self.assertRaisesRegex(SystemExit, "--prune can only be used with a single target"):
            rotate_secret.main(["cf-waf-token", "cloudflare-external-dns-token", "--prune", "tok-1"])
        with self.assertRaisesRegex(SystemExit, "--from-stdin can only be used with a single target"):
            rotate_secret.main(["cf-waf-token", "hcloud-token", "--from-stdin"])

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
        gh_cmds = [entry[1] for entry in calls if entry[0] == "run" and entry[1][0] == "gh"]
        self.assertTrue(gh_cmds)
        for cmd in gh_cmds:
            self.assertIn("--env", cmd)
            self.assertEqual(cmd[cmd.index("--env") + 1], "production")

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

    def test_cloudflare_dns_rotation_creates_verifies_and_prunes(self):
        requests = []
        ssm_writes = []

        def fake_cf(method, path, token, *, body=None, allow_statuses=()):
            requests.append((method, path, token, body))
            if path == "/zones?name=kurza.nl":
                return 200, {"success": True, "result": [{"id": ZONE_KURZA, "name": "kurza.nl", "status": "active", "account": {"id": ACCT_PRIMARY}}]}
            if path == "/zones?name=dylannas.nl":
                return 200, {"success": True, "result": [{"id": ZONE_DYLANNAS, "name": "dylannas.nl", "status": "active", "account": {"id": ACCT_PRIMARY}}]}
            if path.startswith(f"/accounts/{ACCT_PRIMARY}/tokens?") and method == "GET":
                return 200, {
                    "success": True,
                    "result": [{"id": "old-tok-1", "name": "kurza-infra-cloudflare-external-dns-token-20260101T000000Z"}],
                    "result_info": {"total_pages": 1},
                }
            if path.startswith(f"/accounts/{ACCT_PRIMARY}/tokens/permission_groups"):
                return 200, {
                    "success": True,
                    "result": [
                        {"id": "pg-zone-read", "name": "Zone Read", "scopes": ["com.cloudflare.api.account.zone"]},
                        {"id": "pg-dns-write", "name": "DNS Write", "scopes": ["com.cloudflare.api.account.zone"]},
                    ],
                    "result_info": {"total_pages": 1},
                }
            if path == f"/accounts/{ACCT_PRIMARY}/tokens" and method == "POST":
                return 200, {"success": True, "result": {"id": "new-tok-2", "value": "cf-secret-value-xyz"}}
            if path == f"/accounts/{ACCT_PRIMARY}/tokens/verify":
                self.assertEqual(token, "cf-secret-value-xyz")
                return 200, {"success": True, "result": {"status": "active"}}
            if path == f"/accounts/{ACCT_PRIMARY}/tokens/old-tok-1" and method == "DELETE":
                return 200, {"success": True, "result": {"id": "old-tok-1"}}
            raise AssertionError((method, path))

        out = io.StringIO()
        cache = rotate_secret.BootstrapCache()
        with (
            patch.dict(rotate_secret.os.environ, {"CF_BOOTSTRAP_TOKEN": "boot-primary"}, clear=False),
            patch.object(rotate_secret, "require_account"),
            patch.object(rotate_secret, "cf_request", side_effect=fake_cf),
            patch.object(rotate_secret, "ssm_put_parameter", side_effect=lambda name, val, reg: ssm_writes.append((name, val, reg))),
            patch.object(rotate_secret, "sync_and_verify_external_secrets", return_value=True) as mock_sync,
            patch.object(rotate_secret, "prompt_yes_no", return_value=True),
            patch("sys.stdout", out),
        ):
            rotate_secret.rotate_cloudflare_target(
                "cloudflare-external-dns-token",
                "eu-central-1",
                cache,
                ttl_days=90,
            )

        self.assertEqual(ssm_writes, [("/kurza-infrastructure/networking/cloudflare-external-dns-token", "cf-secret-value-xyz", "eu-central-1")])
        post_body = next(b for m, p, _, b in requests if m == "POST")
        self.assertIn("expires_on", post_body)
        resources = post_body["policies"][0]["resources"]
        self.assertEqual(
            resources,
            {
                f"com.cloudflare.api.account.zone.{ZONE_KURZA}": "*",
                f"com.cloudflare.api.account.zone.{ZONE_DYLANNAS}": "*",
            },
        )
        self.assertEqual(post_body["policies"][0]["permission_groups"], [{"id": "pg-zone-read"}, {"id": "pg-dns-write"}])
        mock_sync.assert_called_once_with(
            (("external-dns", "cloudflare-external-dns"), ("cert-manager", "cloudflare-external-dns")),
            ("external-dns", "external-dns"),
        )
        self.assertTrue(any(m == "DELETE" and p.endswith("/old-tok-1") for m, p, _, _ in requests))
        self.assertNotIn("cf-secret-value-xyz", out.getvalue())

    def test_cloudflare_wrong_account_fails_loudly(self):
        def fake_cf(method, path, token, *, body=None, allow_statuses=()):
            return 200, {"success": True, "result": []}

        cache = rotate_secret.BootstrapCache()
        with (
            patch.dict(rotate_secret.os.environ, {"CF_MELANIE_BOOTSTRAP_TOKEN": "wrong-token"}, clear=False),
            patch.object(rotate_secret, "cf_request", side_effect=fake_cf),
            self.assertRaisesRegex(SystemExit, "melanievandegraaf.nl.*right Cloudflare account"),
        ):
            rotate_secret.rotate_cloudflare_target("cloudflare-external-dns-melanie-token", "eu-central-1", cache)

    def test_chained_cloudflare_targets_reuse_primary_token_only(self):
        prompts = []

        def fake_getpass(prompt):
            prompts.append(prompt)
            if "Melanie" in prompt:
                return "melanie-boot"
            return "primary-boot"

        seen_tokens = []

        def fake_rotate_cf(target, region, cache, **kwargs):
            cfg = rotate_secret.CLOUDFLARE_TARGETS[target]
            tok = cache.get(
                cfg.account_key,
                env_var=cfg.env_var,
                label=cfg.account_label,
                console_url=rotate_secret.CF_ACCOUNT_TOKENS_URL,
                instructions="test",
            )
            seen_tokens.append((target, tok))

        with (
            patch.dict(rotate_secret.os.environ, {}, clear=True),
            patch.object(rotate_secret.sys.stdin, "isatty", return_value=False),
            patch.object(rotate_secret.getpass, "getpass", side_effect=fake_getpass),
            patch.object(rotate_secret, "rotate_cloudflare_target", side_effect=fake_rotate_cf),
            patch("sys.stdout", io.StringIO()),
        ):
            rotate_secret.main([
                "cf-waf-token",
                "cloudflare-external-dns-token",
                "cloudflare-external-dns-melanie-token",
            ])

        self.assertEqual(len(prompts), 2)
        self.assertEqual(
            seen_tokens,
            [
                ("cf-waf-token", "primary-boot"),
                ("cloudflare-external-dns-token", "primary-boot"),
                ("cloudflare-external-dns-melanie-token", "melanie-boot"),
            ],
        )

    def test_tailscale_oauth_rotation_updates_both_params_and_prunes_old_client(self):
        ts_calls = []
        ssm_writes = []

        def fake_ts(method, path, token, *, body=None, allow_statuses=()):
            ts_calls.append((method, path, body))
            if method == "GET" and path == "/tailnet/-/keys":
                return 200, {"keys": [{"id": "old-client-id", "description": "kurza-infra-tailscale-operator-oauth-20260101T000000Z"}]}
            if method == "POST" and path == "/tailnet/-/keys":
                return 200, {"id": "new-client-id", "key": "tskey-client-super-secret"}
            if method == "DELETE" and path == "/tailnet/-/keys/old-client-id":
                return 200, {}
            raise AssertionError((method, path))

        out = io.StringIO()
        cache = rotate_secret.BootstrapCache()
        with (
            patch.dict(rotate_secret.os.environ, {"TS_ADMIN_API_KEY": "tskey-api-admin"}, clear=False),
            patch.object(rotate_secret, "require_account"),
            patch.object(rotate_secret, "ssm_get_parameter", return_value="old-client-id"),
            patch.object(rotate_secret, "ssm_put_parameter", side_effect=lambda name, val, reg: ssm_writes.append((name, val))),
            patch.object(rotate_secret, "ts_request", side_effect=fake_ts),
            patch.object(rotate_secret, "ts_verify_oauth_client", return_value=True) as mock_verify,
            patch.object(rotate_secret, "sync_and_verify_external_secrets", return_value=True) as mock_sync,
            patch.object(rotate_secret.sys.stdin, "isatty", return_value=True),
            patch.object(rotate_secret, "prompt_yes_no", return_value=True),
            patch("sys.stdout", out),
        ):
            rotate_secret.rotate_tailscale_oauth("eu-central-1", cache)

        self.assertEqual(
            ssm_writes,
            [
                (rotate_secret.TAILSCALE_CLIENT_ID_PARAM, "new-client-id"),
                (rotate_secret.TAILSCALE_CLIENT_SECRET_PARAM, "tskey-client-super-secret"),
            ],
        )
        post_body = next(b for m, _, b in ts_calls if m == "POST")
        self.assertEqual(post_body["keyType"], "client")
        self.assertEqual(post_body["scopes"], ["services", "devices:core", "auth_keys"])
        self.assertEqual(post_body["tags"], ["tag:kurza-k8s-operator"])
        mock_verify.assert_called_once_with("new-client-id", "tskey-client-super-secret")
        mock_sync.assert_called_once_with((("tailscale", "tailscale-operator-oauth"),), ("tailscale", "operator"))
        self.assertTrue(any(m == "DELETE" and p == "/tailnet/-/keys/old-client-id" for m, p, _ in ts_calls))
        self.assertNotIn("tskey-client-super-secret", out.getvalue())

    def test_tailscale_prune_refuses_active_client_id(self):
        cache = rotate_secret.BootstrapCache()
        with (
            patch.dict(rotate_secret.os.environ, {"TS_ADMIN_API_KEY": "tskey-api-admin"}, clear=False),
            patch.object(rotate_secret, "require_account"),
            patch.object(rotate_secret, "ssm_get_parameter", return_value="active-id"),
            self.assertRaisesRegex(SystemExit, "Refusing to delete active-id"),
        ):
            rotate_secret.rotate_tailscale_oauth("eu-central-1", cache, prune_old="active-id")

    def test_tailscale_alias_manual_mode_writes_secret_only(self):
        with patch.object(rotate_secret, "rotate_ssm_secret") as mock_ssm:
            rotate_secret.main(["tailscale-operator-client-secret", "--manual"])
        mock_ssm.assert_called_once_with("tailscale-operator-client-secret", "eu-central-1", from_stdin=False)


if __name__ == "__main__":
    unittest.main()
