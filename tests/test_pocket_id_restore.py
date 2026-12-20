"""Unit tests for scripts/restore-pocket-id.py (identity reconciliation lives in test_pocket_id_identity.py)."""

import contextlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from pocket_fixtures import (
    GROUP_ID, HEALTHCHECK, REPO_ROOT, SECRET_KEY, TEST_IMAGE, TEST_KEY,
    FakeKubectl, PocketTestCase, b64, fake_age, restore_mod,
)

PVC_KEY = ("-n", "pocket-id", "get", "pvc", "pocket-id-data")


def pvc_claim(uid="one", *, approved=False):
    meta = {"uid": uid, **({"annotations": {restore_mod.APPROVAL_ANNOTATION: uid}} if approved else {})}
    return {"metadata": meta, "status": {"phase": "Bound"}}


@contextlib.contextmanager
def patch_restore_cli(k):
    with (
        patch.object(restore_mod, "require_tools"),
        patch.object(restore_mod, "resolve_kubeconfig", return_value=Path("test")),
        patch.object(restore_mod, "Kubectl", return_value=k),
    ):
        yield


class BackupValidationTests(PocketTestCase):
    def test_decrypt_and_validate_backup(self):
        valid_age, _ = self.make_bundle("valid")
        empty_age, _ = self.make_bundle("empty", user_count=0)
        unsafe_age, _ = self.make_bundle("unsafe", extra_member=(".pocket-id-restore/stale", b"x"))
        corrupt_age, _ = self.make_bundle("corrupt", bad_data_sha=True)
        with patch.object(restore_mod.subprocess, "run", side_effect=fake_age()):
            manifest, secrets_data, data_tar, dbs = restore_mod.decrypt_and_validate_backup(valid_age, self.tmp / "ok")
            self.assertEqual((manifest["pocket_id_image"], secrets_data["encryption_key"], dbs[0]["user_count"]),
                             (TEST_IMAGE, TEST_KEY, 1))
            self.assertTrue(data_tar.is_file())
            *_, empty_dbs = restore_mod.decrypt_and_validate_backup(
                empty_age, self.tmp / "allowed-empty", allow_empty_db=True
            )
            self.assertEqual(empty_dbs[0]["user_count"], 0)
            for name, archive, pattern in (
                ("empty", empty_age, "0 users"),
                ("unsafe", unsafe_age, "Unexpected path"),
                ("corrupt", corrupt_age, "SHA-256 mismatch"),
            ):
                with self.subTest(case=name), self.assertRaisesRegex(restore_mod.RestoreError, pattern):
                    restore_mod.decrypt_and_validate_backup(archive, self.tmp / f"bad-{name}")

    def test_verify_only_writes_private_receipt_without_cluster_calls(self):
        bundle, _ = self.make_bundle(encryption_key="example", oidc_secret="oidc")
        records = {
            ("bitwarden-secrets_secret", "pocket_id_encryption"): {"value": "example", "id": "bw-enc-1"},
            ("pocketid_group", "argocd_admins"): {"id": GROUP_ID},
            ("pocketid_client", "argocd"): {"client_id": "argocd", "client_secret": "oidc"},
            ("bitwarden-secrets_secret", "argocd_client"): {"value": "oidc"},
            ("kubernetes_secret_v1", "argocd_oidc"): {"data": {"client-secret": "oidc"}},
        }
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "resolve_kubeconfig", side_effect=AssertionError),
            patch.object(restore_mod, "read_state", return_value=records),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_age()) as age,
        ):
            self.assertEqual(restore_mod.main(["--verify-only", str(bundle)]), 0)
            records["pocketid_client", "argocd"]["client_secret"] = "different"
            with self.assertRaisesRegex(restore_mod.RestoreError, "OIDC"):
                restore_mod.main(["--verify-only", str(bundle)])
        self.assertEqual(age.call_count, 2)
        self.assertTrue(all(call.args[0][:2] == ["age", "-d"] for call in age.call_args_list))
        (receipt,) = bundle.parent.glob("*.verified.json")
        receipt_text = receipt.read_text(encoding="utf-8")
        self.assertEqual(json.loads(receipt_text)["sha256"], restore_mod.sha256_file(bundle))
        self.assertTrue(all(secret not in receipt_text for secret in ("example", "oidc")))

        repo_bundle = self.tmp / "repo" / "backup.tar.gz.age"
        (repo_bundle.parent / ".git").mkdir(parents=True)
        shutil.copyfile(bundle, repo_bundle)
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "read_state", side_effect=AssertionError),
            patch.object(restore_mod.subprocess, "run", side_effect=AssertionError),
            self.assertRaisesRegex(restore_mod.RestoreError, "outside Git"),
        ):
            restore_mod.main(["--verify-only", str(repo_bundle)])

    def test_decrypt_with_identity_file(self):
        valid_age, _ = self.make_bundle("id-valid")
        key_file = self.tmp / "backup.agekey"
        key_file.write_text("AGE-SECRET-KEY-1TEST", encoding="utf-8")
        with patch.object(restore_mod.subprocess, "run", side_effect=fake_age()) as age:
            restore_mod.decrypt_and_validate_backup(valid_age, self.tmp / "id-ok", identity_file=key_file)
        self.assertEqual(age.call_args.args[0][:4], ["age", "-d", "-i", str(key_file)])
        with self.assertRaisesRegex(restore_mod.RestoreError, "identity file not found"):
            restore_mod.decrypt_and_validate_backup(valid_age, self.tmp / "id-missing", identity_file=self.tmp / "missing")


class EncryptionKeyTests(PocketTestCase):
    def test_bws_server_args_mapping(self):
        cases = (
            ({"BWS_API_URL": "https://api.bitwarden.eu"}, ["--server-url", "https://vault.bitwarden.eu"]),
            ({"BWS_API_URL": "https://api.bitwarden.com"}, []),
            ({"BWS_SERVER_URL": "https://vault.example.test"}, ["--server-url", "https://vault.example.test"]),
        )
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(restore_mod.bws_server_args("KurzaCationer/infrastructure", self.tmp), expected)

    def test_skips_when_matching_or_blocks_without_bw_id(self):
        key_sha = restore_mod.sha256_bytes(b"backup-key")
        for current, bw_id, pattern in (
            (b"backup-key", "bw-enc-1", None),
            (b"other", None, "encryption-key UUID"),
            (b"other", "set-by-bootstrap", "encryption-key UUID"),
        ):
            state = {"current_encryption_key_sha256": restore_mod.sha256_bytes(current), "encryption_bw_id": bw_id}
            expect = self.assertRaisesRegex(restore_mod.RestoreError, pattern) if pattern else contextlib.nullcontext()
            with self.subTest(bw_id=bw_id), patch.object(restore_mod.subprocess, "run") as run, expect:
                restore_mod.reconcile_encryption_key(
                    FakeKubectl(), "owner/repo", state, "backup-key", key_sha, self.tmp
                )
            run.assert_not_called()

    def test_updates_bitwarden_and_waits_for_resync(self):
        backup_key = "old-restored-encryption-key"
        backup_sha = restore_mod.sha256_bytes(backup_key.encode("utf-8"))
        k = FakeKubectl({SECRET_KEY: [
            None,
            {"data": {"encryption-key": b64(backup_key)}},
            {"data": {"encryption-key": b64("stale-key"), "api-key": b64("api-key-val")}},
            {"data": {"encryption-key": b64(backup_key), "api-key": b64("api-key-val")}},
        ]})
        state = {"current_encryption_key_sha256": restore_mod.sha256_bytes(b"new-key"), "encryption_bw_id": "bw-enc-1"}
        bws_ok = subprocess.CompletedProcess(["bws"], 0, "", "")
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "bws_server_args", return_value=["--server-url", "https://vault.bitwarden.eu"]),
            patch.object(restore_mod, "refresh_bootstrap_encryption_key_state") as refresh_state,
            patch.object(restore_mod.time, "sleep") as sleep,
            patch.dict(os.environ, {"BWS_ACCESS_TOKEN": "token-abc"}, clear=True),
            patch.object(restore_mod.subprocess, "run", return_value=bws_ok) as bws,
        ):
            returned = restore_mod.reconcile_encryption_key(
                k, "owner/repo", state, backup_key, backup_sha, self.tmp, repo_root=REPO_ROOT
            )
        self.assertEqual(returned, "token-abc")
        refresh_state.assert_called_once_with(REPO_ROOT, "owner/repo", "token-abc", backup_key)
        self.assertEqual(bws.call_args.args[0], [
            "bws", "--server-url", "https://vault.bitwarden.eu", "secret", "edit",
            "--output", "none", "--value", backup_key, "bw-enc-1",
        ])
        self.assertEqual(bws.call_args.kwargs["env"]["BWS_ACCESS_TOKEN"], "token-abc")
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(k.calls[0][:4], ("-n", "pocket-id", "annotate", "bitwardensecret"))
        self.assertEqual(k.calls[1], ("-n", "pocket-id", "delete", "secret", "pocket-id", "--ignore-not-found=true"))
        self.assertEqual(k.calls[2:], [SECRET_KEY] * 4)

    def test_refresh_bootstrap_encryption_key_state_checks_match_and_drift(self):
        backup_key = "restored-encryption-key"
        gh_vars = ["state-bucket", "eu-central-1", "org-1", "proj-1", "example.ts.net"]
        tf_calls = []

        def fake_tf(cmd, **kwargs):
            tf_calls.append((cmd, kwargs.get("env")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=gh_vars),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_tf),
            patch.object(
                restore_mod,
                "read_state",
                return_value={("bitwarden-secrets_secret", "pocket_id_encryption"): {"value": backup_key}},
            ),
            patch.dict(os.environ, {}, clear=True),
        ):
            restore_mod.refresh_bootstrap_encryption_key_state(REPO_ROOT, "owner/repo", "tok-123", backup_key)

        self.assertEqual(tf_calls[0][0][2], "init")
        apply_cmd, apply_env = tf_calls[1]
        self.assertIn("-refresh-only", apply_cmd)
        self.assertIn("-target=bitwarden-secrets_secret.pocket_id_encryption", apply_cmd)
        self.assertIn("-auto-approve", apply_cmd)
        self.assertEqual(apply_env["BW_ACCESS_TOKEN"], "tok-123")
        self.assertEqual(apply_env["TF_VAR_bitwarden_operator_access_token"], "unused-for-refresh")

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=gh_vars),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_tf),
            patch.object(
                restore_mod,
                "read_state",
                return_value={("bitwarden-secrets_secret", "pocket_id_encryption"): {"value": "stale-key"}},
            ),
            patch.dict(os.environ, {"BWS_OPERATOR_ACCESS_TOKEN": "op-tok"}, clear=True),
            self.assertRaisesRegex(restore_mod.RestoreError, "does not match the restored backup key"),
        ):
            restore_mod.refresh_bootstrap_encryption_key_state(REPO_ROOT, "owner/repo", "tok-123", backup_key)

    def test_refresh_bootstrap_state_redacts_secrets_on_failure(self):
        gh_vars = ["state-bucket", "eu-central-1", "org-1", "proj-1", "example.ts.net"]
        backup_key = "secret-enc-key"
        token = "secret-bws-token"
        failed = subprocess.CompletedProcess(["terraform"], 1, "", f"boom {token} {backup_key}")
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=gh_vars),
            patch.object(restore_mod.subprocess, "run", side_effect=[
                subprocess.CompletedProcess(["terraform"], 0, "", ""),
                failed,
            ]),
            self.assertRaises(restore_mod.RestoreError) as err,
        ):
            restore_mod.refresh_bootstrap_encryption_key_state(REPO_ROOT, "owner/repo", token, backup_key)
        self.assertNotIn(token, str(err.exception))
        self.assertNotIn(backup_key, str(err.exception))


class AccessControlTests(PocketTestCase):
    def test_resume_refuses_approved_claim_before_restricting_access(self):
        k = FakeKubectl({PVC_KEY: pvc_claim(approved=True)})
        with (
            patch_restore_cli(k),
            patch.object(restore_mod, "restrict_access") as restrict,
            self.assertRaisesRegex(restore_mod.RestoreError, "already approved"),
        ):
            restore_mod.main(["--resume-identity"])
        restrict.assert_not_called()

    def test_resume_only_reconciles_identity_and_offers_release(self):
        for answer in ("y", ""):
            k = FakeKubectl({PVC_KEY: pvc_claim()})
            with (
                self.subTest(answer=answer),
                patch_restore_cli(k),
                patch.object(restore_mod, "maintenance", return_value=contextlib.nullcontext("101")),
                patch.object(restore_mod, "restrict_access") as restrict,
                patch.object(restore_mod, "reconcile_identity_for_fresh_rebuild") as reconcile,
                patch.object(restore_mod, "publish") as publish,
                patch.object(restore_mod, "decrypt_and_validate_backup", side_effect=AssertionError),
                patch.object(restore_mod, "stage_data_volume", side_effect=AssertionError),
                patch.object(restore_mod, "reconcile_encryption_key", side_effect=AssertionError),
                patch("builtins.input", side_effect=["resume", answer]),
            ):
                self.assertEqual(restore_mod.main(["--resume-identity", "--repository", "owner/repo"]), 0)
                restrict.assert_called_once_with(k, "owner/repo", "one", "101")
                reconcile.assert_called_once_with(k, REPO_ROOT, "owner/repo", [], resume_mode=True)
                if answer == "y":
                    publish.assert_called_once_with(k, "owner/repo", "one", owner="101")
                else:
                    publish.assert_not_called()
                self.assertEqual(k.calls[-1], HEALTHCHECK)
                self.assertFalse(k.patches)

    def test_access_choice_independent_of_overwrite(self):
        args = restore_mod.parse_args(["backup.age", "--yes"])
        for answer, expected in (("", False), ("no", False), ("YES", True), ("y", True)):
            with self.subTest(answer=answer), patch("builtins.input", return_value=answer):
                self.assertEqual(restore_mod.should_release(args), expected)
        with patch("builtins.input", side_effect=EOFError):
            self.assertFalse(restore_mod.should_release(args))
        with patch("builtins.input", side_effect=AssertionError):
            for flag, expected in (("--release", True), ("--keep-restricted", False)):
                with self.subTest(flag=flag):
                    self.assertEqual(restore_mod.should_release(restore_mod.parse_args(["a", flag])), expected)

    def test_release_later_never_restores_data(self):
        k = FakeKubectl({PVC_KEY: [pvc_claim(), pvc_claim(), pvc_claim(approved=True)]})
        with (
            patch_restore_cli(k),
            patch.object(restore_mod, "dispatch_and_watch_enrollment") as dispatch,
            patch.object(restore_mod, "decrypt_and_validate_backup", side_effect=AssertionError),
            patch("builtins.input", return_value="release"),
        ):
            self.assertEqual(restore_mod.main(["--release-only", "--repository", "owner/repo"]), 0)
        dispatch.assert_called_once_with("owner/repo", action="release", claim_uid="one", maintenance_run="")

    def test_restrict_even_without_approval_and_never_release_replacement(self):
        claim = pvc_claim()
        k = FakeKubectl({PVC_KEY: claim})
        with patch.object(restore_mod, "dispatch_and_watch_enrollment") as dispatch:
            restore_mod.restrict_access(k, "repo", "one")
            claim["metadata"]["uid"] = "two"
            with self.assertRaises(restore_mod.RestoreError):
                restore_mod.publish(k, "repo", "one")
            dispatch.assert_called_once_with("repo", action="restrict", claim_uid="one", maintenance_run="")


@unittest.skipUnless(shutil.which("busybox"), "BusyBox needed for helper shell tests")
class DataStagingTests(PocketTestCase):
    def test_staged_transfer_and_rollback(self):
        _, manifest = self.make_bundle()
        payload = (self.tmp / "build" / "data.tar.gz").read_bytes()
        digest = manifest["fingerprints"]["data_tar_gz_sha256"]
        volume, marker = self.tmp / "volume", self.tmp / "volume" / ".pocket-id-restore"
        (volume / "lost+found").mkdir(parents=True)
        (volume / ".old").write_bytes(b"old")
        (volume / "pocket-id.db").write_bytes(b"original")

        def helper(script, data=b""):
            return subprocess.run(
                ["busybox", "sh", "-c", script.replace("cd /app/data", "cd ."), "test", digest],
                cwd=volume, capture_output=True, input=data,
            )

        marker.mkdir()
        self.assertNotEqual(helper(restore_mod.STAGE_DATA, payload).returncode, 0)
        self.assertTrue(marker.is_dir())
        marker.rmdir()
        self.assertNotEqual(helper(restore_mod.STAGE_DATA, payload[:100]).returncode, 0)
        self.assertFalse(marker.exists())
        self.assertEqual((volume / "pocket-id.db").read_bytes(), b"original")

        for fail in (True, False):
            with self.subTest(fail=fail):
                self.assertEqual(helper(restore_mod.STAGE_DATA, payload).returncode, 0)
                fault = 'mv() { case "$1" in */new/uploads) return 1;; esac; command mv "$@"; }\n'
                result = helper((fault if fail else "") + restore_mod.INSTALL_DATA)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((volume / "lost+found").is_dir())
                self.assertFalse(marker.exists())
                if fail:
                    self.assertEqual(result.stdout.strip(), b"rolled-back")
                    self.assertEqual((volume / ".old").read_bytes(), b"old")
                    self.assertEqual((volume / "pocket-id.db").read_bytes(), b"original")
                else:
                    self.assertEqual(result.stdout.strip(), b"installed")
                    self.assertFalse((volume / ".old").exists())
                    self.assertEqual((volume / "uploads/avatar.txt").read_bytes(), b"avatar-bytes")
                    self.assertEqual(restore_mod.inspect_sqlite_databases(volume), manifest["sqlite_databases"])


if __name__ == "__main__":
    unittest.main()
