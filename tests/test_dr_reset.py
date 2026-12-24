"""Unit tests for .github/scripts/dr_reset.py."""

import contextlib
import errno
import io
import json
import os
import socket
import ssl
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import dr_reset
import lifecycle
import terraform_apply

VALID_KUBECONFIG = """
apiVersion: v1
kind: Config
clusters:
  - name: test
    cluster:
      server: https://100.64.0.10:6443
users:
  - name: admin
    user: {}
"""

BASE_ENV = {
    "GITHUB_REF": "refs/heads/main",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_RUN_ATTEMPT": "1",
    "CONFIRMATION": "reset-dead-cluster",
    "RECOVERY": "verified",
    "TF_STATE_BUCKET": "test-state-bucket",
}


def make_cluster_state(kubeconfig=VALID_KUBECONFIG):
    return json.dumps({
        "version": 4,
        "terraform_version": "1.17.3",
        "serial": 7,
        "lineage": "11111111-1111-1111-1111-111111111111",
        "outputs": {"kubeconfig": {"value": kubeconfig, "type": "string", "sensitive": True}},
        "resources": [{"mode": "managed", "type": "hcloud_server", "name": "node", "instances": [{}]}],
    }).encode("utf-8")


def make_generic_state(resource_type="aws_ssm_parameter", name="pocket_id_encryption"):
    return json.dumps({
        "version": 4,
        "terraform_version": "1.17.3",
        "serial": 3,
        "lineage": "22222222-2222-2222-2222-222222222222",
        "outputs": {},
        "resources": [{"mode": "managed", "type": resource_type, "name": name, "instances": [{}]}],
    }).encode("utf-8")


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeS3:
    def __init__(self, objects, *, versioning: str | None = "Enabled", corrupt_archive=False):
        self.objects = dict(objects)
        self.versioning = versioning
        self.corrupt_archive = corrupt_archive
        self.calls = []

    def __call__(self, verb, *args):
        self.calls.append((verb, args))
        if verb == "get-bucket-versioning":
            return json.dumps({"Status": self.versioning} if self.versioning is not None else {})
        if verb == "list-objects-v2":
            prefix = args[args.index("--prefix") + 1]
            contents = [{"Key": k} for k in sorted(self.objects) if k.startswith(prefix)]
            return json.dumps({"Contents": contents})
        if verb == "get-object":
            key = args[args.index("--key") + 1]
            Path(args[-1]).write_bytes(self.objects[key])
            return "{}"
        if verb == "copy-object":
            src = args[args.index("--copy-source") + 1].split("/", 1)[1]
            dst = args[args.index("--key") + 1]
            data = self.objects[src]
            self.objects[dst] = b"corrupted" if self.corrupt_archive else data
            return "{}"
        if verb == "put-object":
            key = args[args.index("--key") + 1]
            body = Path(args[args.index("--body") + 1]).read_bytes()
            self.objects[key] = body
            return "{}"
        raise AssertionError(f"Unexpected s3api verb: {verb}")


class DrResetTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def test_validate_inputs_rejects_bad_requests(self):
        with patch.dict(os.environ, BASE_ENV, clear=True):
            dr_reset.validate_inputs()
        bad_cases = (
            {"CONFIRMATION": "destroy"},
            {"CONFIRMATION": "RESET-DEAD-CLUSTER"},
            {"RECOVERY": "retire"},
            {"RECOVERY": ""},
            {"GITHUB_REF": "refs/heads/feature"},
            {"GITHUB_EVENT_NAME": "push"},
            {"GITHUB_RUN_ATTEMPT": "2"},
            {"TF_STATE_BUCKET": "  "},
        )
        for override in bad_cases:
            with self.subTest(override=override), patch.dict(os.environ, {**BASE_ENV, **override}, clear=True):
                with self.assertRaises(SystemExit):
                    dr_reset.validate_inputs()

    def test_check_bucket_versioning(self):
        for status, should_pass in (("Enabled", True), ("Suspended", False), (None, False)):
            fake = FakeS3({}, versioning=status)
            with self.subTest(status=status), patch.object(dr_reset, "aws", side_effect=fake):
                if should_pass:
                    dr_reset.check_bucket_versioning()
                else:
                    with self.assertRaisesRegex(SystemExit, "Enabled"):
                        dr_reset.check_bucket_versioning()

    def test_probe_kubernetes_api_refuses_live_and_auth_errors(self):
        url = "https://100.64.0.10:6443/version"
        refusal_cases = (
            ("http-200", FakeResponse(200), "HTTP 200"),
            ("http-401", HTTPError(url, 401, "Unauthorized", Message(), None), "HTTP 401"),
            ("http-403", HTTPError(url, 403, "Forbidden", Message(), None), "HTTP 403"),
            ("http-503", HTTPError(url, 503, "Unavailable", Message(), None), "HTTP 503"),
            ("ssl-err", ssl.SSLError("cert expired"), "TLS endpoint responded"),
            ("url-ssl-err", URLError(ssl.SSLError("bad cert")), "TLS endpoint responded"),
            ("conn-reset", ConnectionResetError("reset"), "connection reset"),
            ("url-conn-reset", URLError(ConnectionResetError("reset")), "connection reset"),
        )
        for label, effect, expected in refusal_cases:
            with self.subTest(case=label):
                if isinstance(effect, FakeResponse):
                    ctx = patch.object(dr_reset, "urlopen", return_value=effect)
                else:
                    ctx = patch.object(dr_reset, "urlopen", side_effect=effect)
                with ctx:
                    reachable, reason = dr_reset.probe_kubernetes_api(VALID_KUBECONFIG)
                self.assertTrue(reachable)
                self.assertIn(expected, reason)

        reachable, reason = dr_reset.probe_kubernetes_api("not: valid: [kubeconfig")
        self.assertTrue(reachable)
        self.assertTrue(reason)

    def test_probe_kubernetes_api_allows_unreachable(self):
        unreachable_cases = (
            URLError(TimeoutError("timed out")),
            TimeoutError("timed out"),
            URLError(ConnectionRefusedError("refused")),
            URLError(socket.gaierror("no such host")),
            URLError(OSError(errno.EHOSTUNREACH, "no route to host")),
            URLError(OSError(errno.ENETUNREACH, "network unreachable")),
        )
        for effect in unreachable_cases:
            with self.subTest(effect=repr(effect)), patch.object(dr_reset, "urlopen", side_effect=effect):
                reachable, _ = dr_reset.probe_kubernetes_api(VALID_KUBECONFIG)
                self.assertFalse(reachable)

    def test_reset_refuses_when_cluster_api_responds(self):
        url = "https://100.64.0.10:6443/version"
        original = {
            "cluster/terraform.tfstate": make_cluster_state(),
            "bootstrap/terraform.tfstate": make_generic_state(),
            "identity/terraform.tfstate": make_generic_state("pocketid_group", "argocd_admins"),
            "cluster/deployment-status": b"enabled",
        }
        for code in (401, 403):
            fake = FakeS3(original)
            with (
                self.subTest(code=code),
                patch.dict(os.environ, BASE_ENV, clear=True),
                patch.object(dr_reset, "aws", side_effect=fake),
                patch.object(dr_reset, "urlopen", side_effect=HTTPError(url, code, "denied", Message(), None)),
                self.assertRaisesRegex(SystemExit, f"HTTP {code}"),
            ):
                dr_reset.reset()
            self.assertEqual(fake.objects, original)
            self.assertFalse(any(verb in ("copy-object", "put-object") for verb, _ in fake.calls))

    def test_reset_stops_before_mutation_if_archive_verification_fails(self):
        original = {
            "cluster/terraform.tfstate": make_cluster_state(),
            "cluster/deployment-status": b"enabled",
        }
        fake = FakeS3(original, corrupt_archive=True)
        with (
            patch.dict(os.environ, BASE_ENV, clear=True),
            patch.object(dr_reset, "aws", side_effect=fake),
            patch.object(dr_reset, "urlopen", side_effect=URLError(TimeoutError("offline"))),
            self.assertRaisesRegex(SystemExit, "Archive verification failed"),
        ):
            dr_reset.reset()
        self.assertEqual(fake.objects["cluster/terraform.tfstate"], original["cluster/terraform.tfstate"])
        self.assertEqual(fake.objects["cluster/deployment-status"], b"enabled")
        self.assertFalse(any(verb == "put-object" for verb, _ in fake.calls))

    def test_reset_archives_verifies_writes_empty_v4_states_and_disables(self):
        original = {
            "cluster/terraform.tfstate": make_cluster_state(),
            "bootstrap/terraform.tfstate": make_generic_state(),
            "identity/terraform.tfstate": make_generic_state("pocketid_group", "argocd_admins"),
            "cluster/deployment-status": b"destroying",
        }
        fake = FakeS3(original)
        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            env = {**BASE_ENV, "GITHUB_STEP_SUMMARY": str(summary_file)}
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(dr_reset, "aws", side_effect=fake),
                patch.object(lifecycle, "aws", side_effect=fake),
                patch.object(dr_reset, "urlopen", side_effect=URLError(ConnectionRefusedError("dead"))),
            ):
                dr_reset.reset()

            archived_keys = sorted(k for k in fake.objects if k.startswith("archive/"))
            self.assertEqual(len(archived_keys), 4)
            prefix = archived_keys[0].split("/", 2)[0] + "/" + archived_keys[0].split("/", 2)[1] + "/"
            for key, raw in original.items():
                self.assertEqual(fake.objects[prefix + key], raw)

            for state_key in dr_reset.STATE_KEYS:
                reset_raw = fake.objects[state_key]
                parsed = json.loads(reset_raw)
                self.assertEqual(parsed["version"], 4)
                self.assertEqual(parsed["resources"], [])
                self.assertEqual(parsed["outputs"], {})
                with patch.object(terraform_apply, "terraform", return_value=reset_raw):
                    self.assertEqual(terraform_apply.managed_resources(), set())

            self.assertEqual(fake.objects["cluster/deployment-status"], b"disabled")

            copy_idx = next(i for i, (v, _) in enumerate(fake.calls) if v == "copy-object")
            put_idx = next(i for i, (v, _) in enumerate(fake.calls) if v == "put-object")
            self.assertLess(copy_idx, put_idx)

            summary = summary_file.read_text(encoding="utf-8")
            self.assertIn(prefix, summary)
            self.assertIn("AWS SSM Parameter Store", summary)
            self.assertIn("Tailscale", summary)
            self.assertIn("Cloudflare", summary)
            self.assertIn("Hetzner", summary)


if __name__ == "__main__":
    unittest.main()
