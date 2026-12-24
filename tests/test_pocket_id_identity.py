"""Unit tests for the identity reconciliation step of scripts/restore-pocket-id.py."""

import contextlib
import subprocess
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

from pocket_fixtures import GROUP_ID, REPO_ROOT, SECRET_KEY, FakeKubectl, PocketTestCase, b64, restore_mod

BASE_URL = "http://127.0.0.1:19000"
TOKEN = "test-token"
CLIENT_PATH = "/api/admin/clients/argocd"
GROUPS_PATH = "/api/admin/user-groups?search=argocd-admins"


class IdentityReconcileTests(PocketTestCase):
    def make_identity_state(
        self, *, group_id=GROUP_ID, client_id="argocd", client_secret="oidc-secret",
        ssm_secret="oidc-secret", k8s_secret="oidc-secret",
    ):
        return {
            ("pocketid_group", "argocd_admins"): {"id": group_id},
            ("pocketid_client", "argocd"): {"client_id": client_id, "client_secret": client_secret},
            ("aws_ssm_parameter", "argocd_client"): {"value": ssm_secret},
            ("kubernetes_secret_v1", "argocd_oidc"): {"data": {"client-secret": k8s_secret}},
        }

    def run_identity(
        self, *, tracked="", client_id: str | None = "argocd", client_name="Argo CD", answer="replace",
        import_status=0, saved_group=GROUP_ID, live_group=GROUP_ID, concurrent_apply=False,
        mutate_client=False, identity_state=None, secret_payload=None, resume_mode=False,
    ):
        """Run reconcile_identity_for_fresh_rebuild against fake Terraform and Pocket ID API.

        Terraform subcommands and API calls are recorded in order in `self.events`.
        """
        k = FakeKubectl({SECRET_KEY: {"data": {"api-key": b64(TOKEN)}}})
        self.events, self.prompts, self.port_forwards = [], 0, 0
        client_gets = 0
        state_map = identity_state if identity_state is not None else self.make_identity_state()

        def fake_tf(cmd, **kwargs):
            nonlocal tracked
            self.events.append(cmd[2])
            if cmd[2] != "import":
                return subprocess.CompletedProcess(cmd, 0, tracked if cmd[2] == "state" else "", "")
            self.assertEqual(cmd[-2:], ["pocketid_group.argocd_admins", GROUP_ID])
            env = kwargs["env"]
            self.assertEqual((env["POCKETID_BASE_URL"], env["POCKETID_API_TOKEN"]), (BASE_URL, TOKEN))
            self.assertNotIn(TOKEN, " ".join(cmd))
            config = Path(next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("-config=")))
            self.assertNotIn(TOKEN, (config / "main.tf").read_text(encoding="utf-8"))
            tracked += "\npocketid_group.argocd_admins" if import_status == 0 else ""
            tracked += "\npocketid_client.argocd" if concurrent_apply else ""
            return subprocess.CompletedProcess(cmd, import_status, "", f"failed {TOKEN}")

        def fake_api(url, key, method, path, **kwargs):
            nonlocal client_gets
            self.assertEqual((url, key), (BASE_URL, TOKEN))
            self.events.append((method, path))
            if (method, path) == ("GET", GROUPS_PATH):
                return {"data": [{"name": "argocd-admins", "id": live_group}]}
            if (method, path) == ("GET", CLIENT_PATH):
                client_gets += 1
                name = "Changed" if mutate_client and client_gets > 1 else client_name
                return {"id": client_id, "name": name} if client_id else None
            if (method, path) == ("DELETE", CLIENT_PATH):
                return None
            raise AssertionError(f"Unexpected API call: {method} {path}")

        dbs = [] if resume_mode else [{"argocd_admins_group_id": saved_group}]
        payload = secret_payload if secret_payload is not None else (
            None if resume_mode else {"argocd_oidc_client_secret": "oidc-secret"}
        )

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=["bucket", "eu-central-1"]),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_tf),
            patch.object(restore_mod, "read_state", return_value=state_map),
            patch.object(restore_mod, "port_forward_pocket_id", return_value=contextlib.nullcontext(BASE_URL)) as pf,
            patch.object(restore_mod, "pocket_api_request", side_effect=fake_api),
            patch.object(restore_mod, "urlopen", side_effect=AssertionError("unexpected public request")),
            patch("builtins.input", return_value=answer) as prompt,
        ):
            try:
                restore_mod.reconcile_identity_for_fresh_rebuild(
                    k, REPO_ROOT, "owner/repo", dbs, secret_payload=payload, resume_mode=resume_mode
                )
            finally:
                self.prompts, self.port_forwards = prompt.call_count, pf.call_count

    def test_verifies_when_already_tracked_instead_of_skipping(self):
        self.run_identity(tracked="pocketid_group.argocd_admins\npocketid_client.argocd")
        self.assertEqual(self.port_forwards, 1)
        self.assertEqual(self.events, ["init", "state", ("GET", GROUPS_PATH), ("GET", CLIENT_PATH)])

    def test_tracked_mismatch_fails_fast_without_leaking_secrets(self):
        tracked = "pocketid_group.argocd_admins\npocketid_client.argocd"
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"saved_group": "other-group"}, "does not match the restored archive"),
            ({"live_group": "other-live-group"}, "does not match live Pocket ID"),
            ({"identity_state": self.make_identity_state(ssm_secret="wrong-ssm")}, "SSM"),
            ({"identity_state": self.make_identity_state(k8s_secret="wrong-k8s")}, "Kubernetes"),
            ({"secret_payload": {"argocd_oidc_client_secret": "other-oidc"}}, "restored backup archive"),
            ({"secret_payload": {}}, "missing argocd_oidc_client_secret"),
            ({"client_id": None}, "missing or mismatched"),
            ({"client_name": "Wrong Name"}, "missing or mismatched"),
        )
        for kwargs, pattern in cases:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(restore_mod.RestoreError, pattern) as err:
                self.run_identity(tracked=tracked, **kwargs)
            msg = str(err.exception)
            self.assertNotIn("oidc-secret", msg)
            self.assertNotIn("wrong-ssm", msg)
            self.assertNotIn("wrong-k8s", msg)
            self.assertNotIn("other-oidc", msg)
            self.assertNotIn(TOKEN, msg)

    def test_resume_mode_skips_archive_but_still_verifies_live_and_state(self):
        tracked = "pocketid_group.argocd_admins\npocketid_client.argocd"
        self.run_identity(tracked=tracked, resume_mode=True)
        self.assertEqual(self.port_forwards, 1)
        self.assertEqual(self.events, ["init", "state", ("GET", GROUPS_PATH), ("GET", CLIENT_PATH)])

        with self.assertRaisesRegex(restore_mod.RestoreError, "does not match live Pocket ID"):
            self.run_identity(tracked=tracked, resume_mode=True, live_group="drifted-group")

    def test_import_through_port_forward_before_client_replacement(self):
        self.run_identity()
        self.assertEqual(self.prompts, 1)
        self.assertEqual(self.events, [
            "init", "state", ("GET", GROUPS_PATH), "import",
            ("GET", CLIENT_PATH), "state", ("GET", CLIENT_PATH), ("DELETE", CLIENT_PATH),
        ])

    def test_recovery_test_profile_passes_tf_data_dir_and_profile_to_identity_helpers(self):
        k = FakeKubectl({SECRET_KEY: {"data": {"api-key": b64(TOKEN)}}})
        captured_envs = []
        state_map = self.make_identity_state()

        def fake_tf(cmd, **kwargs):
            captured_envs.append((cmd[2], kwargs.get("env")))
            tracked = "pocketid_group.argocd_admins\npocketid_client.argocd"
            return subprocess.CompletedProcess(cmd, 0, tracked if cmd[2] == "state" else "", "")

        def fake_api(url, key, method, path, **kwargs):
            if path == GROUPS_PATH:
                return {"data": [{"name": "argocd-admins", "id": GROUP_ID}]}
            return {"id": "argocd", "name": "Argo CD"}

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=["test-bucket", "eu-central-1"]),
            patch.object(restore_mod, "tf_data_dir", return_value=self.tmp / "tf-identity"),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_tf),
            patch.object(restore_mod, "read_state", return_value=state_map) as read_state,
            patch.object(restore_mod, "port_forward_pocket_id", return_value=contextlib.nullcontext(BASE_URL)),
            patch.object(restore_mod, "pocket_api_request", side_effect=fake_api),
        ):
            restore_mod.reconcile_identity_for_fresh_rebuild(
                k, REPO_ROOT, "owner/repo", [{"argocd_admins_group_id": GROUP_ID}],
                secret_payload={"argocd_oidc_client_secret": "oidc-secret"},
                profile="recovery-test",
            )
        read_state.assert_called_once_with("identity", profile="recovery-test")
        for step, env in captured_envs:
            self.assertEqual(env["TF_DATA_DIR"], str(self.tmp / "tf-identity"), step)

    def test_assume_yes_skips_replace_prompt_and_keeps_tf_env(self):
        k = FakeKubectl({SECRET_KEY: {"data": {"api-key": b64(TOKEN)}}})
        captured_envs = []
        tracked = ""

        def fake_tf(cmd, **kwargs):
            nonlocal tracked
            captured_envs.append((cmd[2], kwargs.get("env")))
            if cmd[2] == "import":
                tracked = "pocketid_group.argocd_admins"
            return subprocess.CompletedProcess(cmd, 0, tracked if cmd[2] == "state" else "", "")

        def fake_api(url, key, method, path, **kwargs):
            if path == GROUPS_PATH:
                return {"data": [{"name": "argocd-admins", "id": GROUP_ID}]}
            if method == "GET" and path == CLIENT_PATH:
                return {"id": "argocd", "name": "Argo CD"}
            return None

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=["test-bucket", "eu-central-1"]),
            patch.object(restore_mod, "tf_data_dir", return_value=self.tmp / "tf-identity"),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_tf),
            patch.object(restore_mod, "port_forward_pocket_id", return_value=contextlib.nullcontext(BASE_URL)),
            patch.object(restore_mod, "pocket_api_request", side_effect=fake_api),
            patch("builtins.input", side_effect=AssertionError("unexpected replace prompt")),
        ):
            restore_mod.reconcile_identity_for_fresh_rebuild(
                k, REPO_ROOT, "owner/repo", [{"argocd_admins_group_id": GROUP_ID}],
                secret_payload={"argocd_oidc_client_secret": "oidc-secret"},
                profile="recovery-test",
                assume_yes=True,
            )
        for step, env in captured_envs:
            self.assertEqual(env["TF_DATA_DIR"], str(self.tmp / "tf-identity"), step)

    def test_retry_after_replacement_skips_duplicate_import_and_delete(self):
        self.run_identity(tracked="pocketid_group.argocd_admins", client_id=None)
        self.assertEqual((self.prompts, self.events), (0, ["init", "state", ("GET", CLIENT_PATH)]))

    def test_guards_stop_before_deleting_client(self):
        cases: tuple[tuple[dict[str, Any], str, Any], ...] = (
            ({"saved_group": "another-group"}, "does not match", ("GET", GROUPS_PATH)),
            ({"import_status": 1}, "client unchanged", "import"),
            ({"concurrent_apply": True}, "Unexpected identity state", "state"),
            ({"client_id": "unrelated"}, "Unexpected Pocket ID client", ("GET", CLIENT_PATH)),
            ({"client_name": "Other"}, "Unexpected Pocket ID client", ("GET", CLIENT_PATH)),
            ({"answer": "no"}, "Client unchanged", ("GET", CLIENT_PATH)),
            ({"mutate_client": True}, "changed during confirmation", ("GET", CLIENT_PATH)),
        )
        for kwargs, pattern, last_event in cases:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(restore_mod.RestoreError, pattern) as err:
                self.run_identity(**kwargs)
            self.assertNotIn(TOKEN, str(err.exception))
            self.assertEqual(self.events[-1], last_event)
            self.assertNotIn(("DELETE", CLIENT_PATH), self.events)


class PocketApiTests(unittest.TestCase):
    def test_only_optional_client_lookup_accepts_404(self):
        url = "http://127.0.0.1:1411"
        with patch.object(restore_mod, "urlopen", side_effect=HTTPError(url, 404, "Not Found", Message(), None)):
            self.assertIsNone(restore_mod.pocket_api_request(url, "key", "GET", CLIENT_PATH, allow_missing=True))
            for method in ("GET", "DELETE"):
                with self.subTest(method=method), self.assertRaisesRegex(restore_mod.RestoreError, "HTTP 404"):
                    restore_mod.pocket_api_request(url, "key", method, CLIENT_PATH)
        with (
            patch.object(restore_mod, "urlopen", side_effect=HTTPError(url, 403, "Forbidden", Message(), None)),
            self.assertRaisesRegex(restore_mod.RestoreError, "HTTP 403"),
        ):
            restore_mod.pocket_api_request(url, "key", "GET", CLIENT_PATH, allow_missing=True)


if __name__ == "__main__":
    unittest.main()
