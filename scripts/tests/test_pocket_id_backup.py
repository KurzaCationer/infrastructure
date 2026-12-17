"""Unit tests for scripts/backup-pocket-id.py and scripts/restore-pocket-id.py."""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

SCRIPTS_DIR = Path(__file__).resolve().parents[1]


def load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup_mod = load_module("backup_pocket_id", "backup-pocket-id.py")
restore_mod = load_module("restore_pocket_id", "restore-pocket-id.py")


def create_sample_sqlite(db_path: Path, user_count: int = 1, include_group: bool = True) -> None:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL);")
        conn.execute("CREATE TABLE user_groups (id TEXT PRIMARY KEY, name TEXT NOT NULL);")
        for idx in range(user_count):
            conn.execute("INSERT INTO users (id, username) VALUES (?, ?);", (f"u-{idx}", f"admin-{idx}"))
        if include_group:
            conn.execute("INSERT INTO user_groups (id, name) VALUES (?, ?);", ("grp-argocd-123", "argocd-admins"))
        conn.commit()


def build_valid_bundle(
    work_dir: Path,
    *,
    user_count: int = 1,
    encryption_key: str = "super-secret-64-char-encryption-key-value",
    oidc_secret: str | None = "oidc-client-secret-value",
) -> tuple[Path, dict]:
    data_src = work_dir / "data-src"
    data_src.mkdir(parents=True, exist_ok=True)
    create_sample_sqlite(data_src / "pocket-id.db", user_count=user_count)
    uploads = data_src / "uploads"
    uploads.mkdir()
    (uploads / "avatar.txt").write_text("avatar-bytes", encoding="utf-8")

    data_tar = work_dir / "data.tar.gz"
    with tarfile.open(data_tar, "w:gz") as tar:
        tar.add(data_src / "pocket-id.db", arcname="./pocket-id.db")
        tar.add(uploads / "avatar.txt", arcname="./uploads/avatar.txt")

    sqlite_dbs = backup_mod.inspect_sqlite_databases(data_src)
    secrets_payload = {
        "encryption_key": encryption_key,
        "argocd_oidc_client_secret": oidc_secret,
    }
    secrets_path = work_dir / "secrets.json"
    secrets_path.write_text(json.dumps(secrets_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    manifest = {
        "format_version": 1,
        "created_at_utc": "2026-12-17T04:00:00Z",
        "cluster_api_server": "https://100.64.0.1:6443",
        "pocket_id_image": "ghcr.io/pocket-id/pocket-id:v3.2.0",
        "namespace": "pocket-id",
        "pvc_name": "pocket-id-data",
        "pvc_uid": "pvc-uid-1111",
        "bitwarden_refs": {
            "organization_id": "org-1",
            "encryption_key_secret_id": "bw-enc-1",
            "api_key_secret_id": "bw-api-1",
        },
        "data_files_count": 2,
        "sqlite_databases": sqlite_dbs,
        "fingerprints": {
            "data_tar_gz_sha256": backup_mod.sha256_file(data_tar),
            "secrets_json_sha256": backup_mod.sha256_file(secrets_path),
            "encryption_key_sha256": backup_mod.sha256_bytes(encryption_key.encode("utf-8")),
            "argocd_oidc_client_secret_sha256": (
                backup_mod.sha256_bytes(oidc_secret.encode("utf-8")) if oidc_secret else None
            ),
        },
    }
    manifest_path = work_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    bundle_path = work_dir / "bundle.tar.gz"
    backup_mod.create_bundle_archive(bundle_path, data_tar, manifest_path, secrets_path)
    return bundle_path, manifest


class FakeKubectl:
    def __init__(self, json_responses: dict[tuple[str, ...], list | dict | None] | None = None):
        self.calls: list[tuple[str, ...]] = []
        self.patches: list[tuple[str, str, dict]] = []
        self.json_responses = json_responses or {}

    def base_cmd(self) -> list[str]:
        return ["kubectl", "--kubeconfig=fake"]

    def run(self, *args: str, input_bytes: bytes | None = None, check: bool = True, capture_output: bool = True):
        self.calls.append(args)
        return subprocess.CompletedProcess(args=["kubectl", *args], returncode=0, stdout=b"", stderr=b"")

    def json(self, *args: str, allow_not_found: bool = False):
        self.calls.append(args)
        val = self.json_responses.get(args)
        if isinstance(val, list):
            return val.pop(0) if val else None
        return val

    def patch_merge(self, namespace: str, resource: str, patch_obj: dict) -> None:
        self.patches.append((namespace, resource, patch_obj))


class BackupScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pocket-id-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_resolve_output_rejects_git_repo(self):
        repo_path = SCRIPTS_DIR / "should-not-write.tar.gz.age"
        with self.assertRaises(backup_mod.BackupError):
            backup_mod.resolve_output_path(str(repo_path), "20261217T040000Z")

    def test_resolve_output_accepts_external_directory(self):
        out = backup_mod.resolve_output_path(str(self.tmp), "20261217T040000Z")
        self.assertEqual(out, (self.tmp / "pocket-id-backup-20261217T040000Z.tar.gz.age").resolve())

    def test_safe_extract_blocks_path_traversal(self):
        bad_tar = self.tmp / "bad.tar.gz"
        payload = self.tmp / "evil.txt"
        payload.write_text("boom", encoding="utf-8")
        with tarfile.open(bad_tar, "w:gz") as tar:
            tar.add(payload, arcname="../escaped.txt")
        with self.assertRaises(backup_mod.BackupError):
            backup_mod.safe_extract_tar(bad_tar, self.tmp / "out")

    def test_inspect_sqlite_databases_valid_and_corrupt(self):
        good_dir = self.tmp / "good"
        good_dir.mkdir()
        create_sample_sqlite(good_dir / "pocket-id.db", user_count=2)
        dbs = backup_mod.inspect_sqlite_databases(good_dir)
        self.assertEqual(len(dbs), 1)
        self.assertEqual(dbs[0]["integrity"], "ok")
        self.assertEqual(dbs[0]["user_count"], 2)
        self.assertEqual(dbs[0]["argocd_admins_group_id"], "grp-argocd-123")

        corrupt_dir = self.tmp / "corrupt"
        corrupt_dir.mkdir()
        (corrupt_dir / "pocket-id.db").write_bytes(backup_mod.SQLITE_HEADER + b"\xff" * 4096)
        with self.assertRaises(backup_mod.BackupError):
            backup_mod.inspect_sqlite_databases(corrupt_dir)

    def test_quiesce_pauses_both_layers_and_resumes_on_error(self):
        root_auto = {"prune": True, "selfHeal": True}
        app_auto = {"enabled": True, "prune": False, "selfHeal": True}
        k = FakeKubectl(
            {
                ("-n", "argocd", "get", "application", "infrastructure"): {
                    "spec": {"syncPolicy": {"automated": root_auto}}
                },
                ("-n", "argocd", "get", "application", "pocket-id"): {
                    "spec": {"syncPolicy": {"automated": app_auto}}
                },
                ("-n", "pocket-id", "get", "deployment", "pocket-id"): {"spec": {"replicas": 1}},
                ("-n", "pocket-id", "get", "pods", "-l", "app=pocket-id"): [{"items": []}],
            }
        )

        with self.assertRaisesRegex(RuntimeError, "simulated copy error"):
            with backup_mod.quiesce_pocket_id(k):
                raise RuntimeError("simulated copy error")

        self.assertEqual(
            k.patches,
            [
                ("argocd", "application/infrastructure", {"spec": {"syncPolicy": {"automated": None}}}),
                ("argocd", "application/pocket-id", {"spec": {"syncPolicy": {"automated": None}}}),
                ("argocd", "application/pocket-id", {"spec": {"syncPolicy": {"automated": app_auto}}}),
                ("argocd", "application/infrastructure", {"spec": {"syncPolicy": {"automated": root_auto}}}),
            ],
        )
        self.assertIn(("-n", "pocket-id", "scale", "deployment/pocket-id", "--replicas=0"), k.calls)
        self.assertIn(("-n", "pocket-id", "scale", "deployment/pocket-id", "--replicas=1"), k.calls)
        self.assertIn(
            ("-n", "pocket-id", "rollout", "status", "deployment/pocket-id", "--timeout=300s"),
            k.calls,
        )

    def test_verify_encrypted_backup_retries_and_validates(self):
        bundle_path, manifest = build_valid_bundle(self.tmp / "build")
        fake_encrypted = self.tmp / "backup.tar.gz.age"
        shutil.copyfile(bundle_path, fake_encrypted)

        attempts = {"count": 0}

        def fake_age(cmd, check=False):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return subprocess.CompletedProcess(cmd, returncode=1)
            out_idx = cmd.index("-o") + 1
            shutil.copyfile(cmd[-1], cmd[out_idx])
            return subprocess.CompletedProcess(cmd, returncode=0)

        with patch.object(backup_mod.subprocess, "run", side_effect=fake_age):
            backup_mod.verify_encrypted_backup(fake_encrypted, manifest, self.tmp / "verify")

        self.assertEqual(attempts["count"], 2)

    def test_verify_encrypted_backup_detects_manifest_mismatch(self):
        bundle_path, manifest = build_valid_bundle(self.tmp / "build")
        fake_encrypted = self.tmp / "backup.tar.gz.age"
        shutil.copyfile(bundle_path, fake_encrypted)
        wrong_manifest = {**manifest, "pocket_id_image": "ghcr.io/pocket-id/pocket-id:v9.9.9"}

        def fake_age(cmd, check=False):
            out_idx = cmd.index("-o") + 1
            shutil.copyfile(cmd[-1], cmd[out_idx])
            return subprocess.CompletedProcess(cmd, returncode=0)

        with patch.object(backup_mod.subprocess, "run", side_effect=fake_age):
            with self.assertRaises(backup_mod.BackupError):
                backup_mod.verify_encrypted_backup(fake_encrypted, wrong_manifest, self.tmp / "verify")


class RestoreScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pocket-id-restore-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_decrypt_and_validate_backup_accepts_valid_and_rejects_empty_db(self):
        bundle_path, _ = build_valid_bundle(self.tmp / "valid", user_count=1)
        fake_age_file = self.tmp / "valid.tar.gz.age"
        shutil.copyfile(bundle_path, fake_age_file)

        def fake_age(cmd, check=False):
            out_idx = cmd.index("-o") + 1
            shutil.copyfile(cmd[-1], cmd[out_idx])
            return subprocess.CompletedProcess(cmd, returncode=0)

        with patch.object(restore_mod.subprocess, "run", side_effect=fake_age):
            manifest, secrets_data, data_tar, dbs = restore_mod.decrypt_and_validate_backup(
                fake_age_file, self.tmp / "work1"
            )
        self.assertEqual(manifest["pocket_id_image"], "ghcr.io/pocket-id/pocket-id:v3.2.0")
        self.assertEqual(secrets_data["encryption_key"], "super-secret-64-char-encryption-key-value")
        self.assertTrue(data_tar.is_file())
        self.assertEqual(dbs[0]["user_count"], 1)

        empty_bundle, _ = build_valid_bundle(self.tmp / "empty", user_count=0)
        empty_age_file = self.tmp / "empty.tar.gz.age"
        shutil.copyfile(empty_bundle, empty_age_file)
        with patch.object(restore_mod.subprocess, "run", side_effect=fake_age):
            with self.assertRaisesRegex(restore_mod.RestoreError, "0 users"):
                restore_mod.decrypt_and_validate_backup(empty_age_file, self.tmp / "work2")

    def test_bws_server_args_mapping(self):
        with patch.dict(os.environ, {"BWS_API_URL": "https://api.bitwarden.eu"}, clear=True):
            self.assertEqual(
                restore_mod.bws_server_args("KurzaCationer/infrastructure", self.tmp),
                ["--server-url", "https://vault.bitwarden.eu"],
            )
        with patch.dict(os.environ, {"BWS_API_URL": "https://api.bitwarden.com"}, clear=True):
            self.assertEqual(restore_mod.bws_server_args("KurzaCationer/infrastructure", self.tmp), [])
        with patch.dict(os.environ, {"BWS_SERVER_URL": "https://vault.example.test"}, clear=True):
            self.assertEqual(
                restore_mod.bws_server_args("KurzaCationer/infrastructure", self.tmp),
                ["--server-url", "https://vault.example.test"],
            )

    def test_reconcile_encryption_key_skips_when_matching(self):
        key = "matching-key"
        key_sha = restore_mod.sha256_bytes(key.encode("utf-8"))
        k = FakeKubectl()
        cluster_state = {"current_encryption_key_sha256": key_sha, "encryption_bw_id": "bw-enc-1"}
        with patch.object(restore_mod.subprocess, "run") as mock_run:
            restore_mod.reconcile_encryption_key(
                k, "KurzaCationer/infrastructure", cluster_state, key, key_sha, self.tmp
            )
        mock_run.assert_not_called()

    def test_reconcile_encryption_key_updates_bitwarden_and_waits_for_resync(self):
        backup_key = "old-restored-encryption-key"
        backup_sha = restore_mod.sha256_bytes(backup_key.encode("utf-8"))
        encoded_old = base64.b64encode(backup_key.encode("utf-8")).decode("ascii")
        encoded_new = base64.b64encode(b"brand-new-key").decode("ascii")
        encoded_api = base64.b64encode(b"api-key-val").decode("ascii")

        k = FakeKubectl(
            {
                ("-n", "pocket-id", "get", "secret", "pocket-id"): [
                    None,
                    {"data": {"encryption-key": encoded_old, "api-key": encoded_api}},
                ]
            }
        )
        cluster_state = {
            "current_encryption_key_sha256": restore_mod.sha256_bytes(b"brand-new-key"),
            "encryption_bw_id": "bw-enc-uuid-123",
        }

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "bws_server_args", return_value=["--server-url", "https://vault.bitwarden.eu"]),
            patch.object(restore_mod.time, "sleep"),
            patch.dict(os.environ, {"BWS_ACCESS_TOKEN": "token-abc"}, clear=True),
            patch.object(
                restore_mod.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["bws"], 0, stdout="", stderr=""),
            ) as mock_bws,
        ):
            returned = restore_mod.reconcile_encryption_key(
                k, "KurzaCationer/infrastructure", cluster_state, backup_key, backup_sha, self.tmp
            )

        self.assertEqual(returned, "token-abc")
        cmd = mock_bws.call_args.args[0]
        self.assertEqual(
            cmd,
            [
                "bws",
                "--server-url",
                "https://vault.bitwarden.eu",
                "secret",
                "edit",
                "--output",
                "none",
                "--value",
                backup_key,
                "bw-enc-uuid-123",
            ],
        )
        self.assertEqual(mock_bws.call_args.kwargs["env"]["BWS_ACCESS_TOKEN"], "token-abc")
        self.assertIn(("-n", "pocket-id", "delete", "secret", "pocket-id", "--ignore-not-found=true"), k.calls)

    def test_reconcile_identity_skips_when_already_tracked(self):
        k = FakeKubectl()
        tf_outputs = [
            subprocess.CompletedProcess(["terraform"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(
                ["terraform"],
                0,
                stdout="pocketid_group.argocd_admins\npocketid_client.argocd\n",
                stderr="",
            ),
        ]
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "gh_variable_get", side_effect=["bucket-1", "eu-central-1"]),
            patch.object(restore_mod.subprocess, "run", side_effect=tf_outputs) as mock_run,
            patch.object(restore_mod, "port_forward_pocket_id") as mock_pf,
        ):
            restore_mod.reconcile_identity_for_fresh_rebuild(
                k, SCRIPTS_DIR.parent, "KurzaCationer/infrastructure", []
            )
        mock_pf.assert_not_called()
        self.assertEqual(mock_run.call_count, 2)

    def test_reconcile_identity_imports_group_and_deletes_stale_client_on_fresh_rebuild(self):
        api_key_b64 = base64.b64encode(b"pocket-api-token").decode("ascii")
        k = FakeKubectl(
            {
                ("-n", "pocket-id", "get", "secret", "pocket-id"): {
                    "data": {"api-key": api_key_b64}
                }
            }
        )
        tf_outputs = [
            subprocess.CompletedProcess(["terraform"], 0, stdout="", stderr=""),  # init
            subprocess.CompletedProcess(["terraform"], 0, stdout="", stderr=""),  # state list (empty)
            subprocess.CompletedProcess(["terraform"], 0, stdout="Import successful!", stderr=""),  # import
        ]

        api_calls: list[tuple[str, str]] = []

        def fake_api(base_url, api_key, method, path):
            api_calls.append((method, path))
            if method == "GET" and path.startswith("/api/admin/oidc/clients"):
                return {"data": [{"id": "argocd", "name": "Argo CD"}]}
            if method == "DELETE" and path == "/api/admin/oidc/clients/argocd":
                return None
            raise AssertionError(f"Unexpected API call: {method} {path}")

        @contextlib.contextmanager
        def fake_pf(_k):
            yield "http://127.0.0.1:19999"

        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(
                restore_mod,
                "gh_variable_get",
                side_effect=["bucket-1", "eu-central-1", "org-uuid", "https://api.bitwarden.com", "https://identity.bitwarden.com"],
            ),
            patch.object(restore_mod.subprocess, "run", side_effect=tf_outputs) as mock_run,
            patch.object(restore_mod, "port_forward_pocket_id", side_effect=fake_pf),
            patch.object(restore_mod, "pocket_api_request", side_effect=fake_api),
            patch.object(restore_mod, "urlopen", return_value=fake_resp),
            patch.dict(os.environ, {"BWS_ACCESS_TOKEN": "bws-tok"}, clear=True),
        ):
            restore_mod.reconcile_identity_for_fresh_rebuild(
                k,
                SCRIPTS_DIR.parent,
                "KurzaCationer/infrastructure",
                [{"argocd_admins_group_id": "grp-argocd-123"}],
            )

        self.assertEqual(
            api_calls,
            [
                ("GET", "/api/admin/oidc/clients?pagination[limit]=100"),
                ("DELETE", "/api/admin/oidc/clients/argocd"),
            ],
        )
        import_cmd = mock_run.call_args_list[2].args[0]
        self.assertIn("import", import_cmd)
        self.assertIn("pocketid_group.argocd_admins", import_cmd)
        self.assertIn("grp-argocd-123", import_cmd)
        self.assertEqual(mock_run.call_args_list[2].kwargs["env"]["BW_ACCESS_TOKEN"], "bws-tok")

    def test_pocket_api_fallback_on_404(self):
        def fake_req(_base, _key, method, path):
            if path.startswith("/api/admin/"):
                raise HTTPError(path, 404, "Not Found", {}, None)
            return {"data": [{"id": "ok"}]}

        with patch.object(restore_mod, "pocket_api_request", side_effect=fake_req):
            res = restore_mod.pocket_api_with_fallback(
                "http://127.0.0.1:1411", "key", "GET", ("/api/admin/oidc/clients", "/api/oidc/clients")
            )
        self.assertEqual(res, {"data": [{"id": "ok"}]})

    def test_dispatch_watches_only_our_request(self):
        runs = json.dumps([
            {"databaseId": 100, "displayTitle": "Pocket ID release other"},
            {"databaseId": 101, "displayTitle": "Pocket ID release ours", "url": "https://example/runs/101"},
        ])
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod.secrets, "token_hex", return_value="ours"),
            patch.object(restore_mod.subprocess, "run", side_effect=[
                subprocess.CompletedProcess(["gh"], 0),
                subprocess.CompletedProcess(["gh"], 0, stdout=runs),
                subprocess.CompletedProcess(["gh"], 0),
            ]) as run,
        ):
            restore_mod.dispatch_and_watch_enrollment("owner/repo", action="release", claim_uid="one")
        dispatch = run.call_args_list[0].args[0]
        self.assertIn("action=release", dispatch)
        self.assertIn("claim_uid=one", dispatch)
        self.assertIn("request_id=ours", dispatch)
        self.assertFalse(any(arg.startswith("confirmation=") for arg in dispatch))
        self.assertEqual(run.call_args.args[0][:4], ["gh", "run", "watch", "101"])

    def test_verify_only_writes_private_receipt_without_cluster_calls(self):
        bundle, _ = build_valid_bundle(self.tmp / "build", encryption_key="example", oidc_secret="oidc")
        records = {
            ("bitwarden-secrets_secret", "pocket_id_encryption"): {"value": "example", "id": "bw-enc-1"},
            ("pocketid_group", "argocd_admins"): {"id": "grp-argocd-123"},
            ("pocketid_client", "argocd"): {"client_id": "argocd", "client_secret": "oidc"},
            ("bitwarden-secrets_secret", "argocd_client"): {"value": "oidc"},
            ("kubernetes_secret_v1", "argocd_oidc"): {"data": {"client-secret": "oidc"}},
        }

        def fake_age(cmd, check=False):
            self.assertEqual(cmd[:2], ["age", "-d"])
            shutil.copyfile(cmd[-1], cmd[3])
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "resolve_kubeconfig", side_effect=AssertionError),
            patch.object(restore_mod, "read_state", return_value=records),
            patch.object(restore_mod.subprocess, "run", side_effect=fake_age),
        ):
            self.assertEqual(restore_mod.main(["--verify-only", str(bundle)]), 0)
            records["pocketid_client", "argocd"]["client_secret"] = "different"
            with self.assertRaisesRegex(restore_mod.RestoreError, "OIDC"):
                restore_mod.main(["--verify-only", str(bundle)])
        receipt, = bundle.parent.glob("*.verified.json")
        report = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(report["sha256"], restore_mod.sha256_file(bundle))
        self.assertNotIn("example", receipt.read_text(encoding="utf-8"))

    def test_access_choice_independent_of_overwrite(self):
        args = restore_mod.parse_args(["backup.age", "--yes"])
        for answer, expected in (("", False), ("no", False), ("YES", True), ("y", True)):
            with patch("builtins.input", return_value=answer):
                self.assertEqual(restore_mod.should_release(args), expected)
        with patch("builtins.input", side_effect=EOFError):
            self.assertFalse(restore_mod.should_release(args))
        with patch("builtins.input", side_effect=AssertionError):
            for flag, expected in (("--release", True), ("--keep-restricted", False)):
                self.assertEqual(restore_mod.should_release(restore_mod.parse_args(["a", flag])), expected)

    def test_release_later_never_restores_data(self):
        claim = {"metadata": {"uid": "one"}, "status": {"phase": "Bound"}}
        approved = {"metadata": {"uid": "one", "annotations": {restore_mod.APPROVAL_ANNOTATION: "one"}},
                    "status": {"phase": "Bound"}}
        k = FakeKubectl({("-n", "pocket-id", "get", "pvc", "pocket-id-data"): [claim, claim, approved]})
        with (
            patch.object(restore_mod, "require_tools"),
            patch.object(restore_mod, "resolve_kubeconfig", return_value=Path("test")),
            patch.object(restore_mod, "Kubectl", return_value=k),
            patch.object(restore_mod, "dispatch_and_watch_enrollment") as dispatch,
            patch.object(restore_mod, "decrypt_and_validate_backup", side_effect=AssertionError),
            patch("builtins.input", return_value="release"),
        ):
            self.assertEqual(restore_mod.main(["--release-only", "--repository", "owner/repo"]), 0)
        dispatch.assert_called_once_with("owner/repo", action="release", claim_uid="one")

    def test_restrict_even_without_approval_and_never_release_replacement(self):
        claim = {"metadata": {"uid": "one"}, "status": {"phase": "Bound"}}
        k = FakeKubectl({("-n", "pocket-id", "get", "pvc", "pocket-id-data"): claim})
        with patch.object(restore_mod, "dispatch_and_watch_enrollment") as dispatch:
            restore_mod.restrict_access(k, "repo", "one")
            claim["metadata"]["uid"] = "two"
            with self.assertRaises(restore_mod.RestoreError):
                restore_mod.publish(k, "repo", "one")
            dispatch.assert_called_once_with("repo", action="restrict", claim_uid="one")

    def test_uncertain_install_does_not_restart_or_enable_sync(self):
        k = FakeKubectl({
            ("-n", "pocket-id", "get", "deployment", "pocket-id"): {"spec": {"replicas": 1}},
            **{("-n", "argocd", "get", "application", name):
               {"spec": {"syncPolicy": {"automated": {"selfHeal": True}}}}
               for name in ("infrastructure", "pocket-id")},
        })
        with self.assertRaisesRegex(restore_mod.RestoreError, "remains stopped"):
            with restore_mod.quiesce_pocket_id(k) as progress:
                progress.safe_to_resume = False
                raise RuntimeError("lost connection")
        self.assertFalse(any("--replicas=1" in call for call in k.calls))
        self.assertEqual(len(k.patches), 2)

    @unittest.skipUnless(shutil.which("busybox"), "BusyBox needed for helper shell tests")
    def test_staged_transfer_and_rollback(self):
        bundle, manifest = build_valid_bundle(self.tmp / "build")
        data = bundle.parent / "data.tar.gz"
        digest = manifest["fingerprints"]["data_tar_gz_sha256"]
        volume = self.tmp / "volume"
        volume.mkdir()
        (volume / "lost+found").mkdir()
        (volume / ".old").write_bytes(b"old")
        (volume / "pocket-id.db").write_bytes(b"original")

        def helper(script, payload=b""):
            script = script.replace("cd /app/data", "cd .")
            return subprocess.run(["busybox", "sh", "-c", script, "test", digest],
                                  cwd=volume, capture_output=True, input=payload)

        payload = data.read_bytes()
        self.assertNotEqual(helper(restore_mod.STAGE_DATA, payload[:100]).returncode, 0)
        self.assertFalse((volume / ".pocket-id-restore").exists())
        self.assertEqual((volume / "pocket-id.db").read_bytes(), b"original")
        for fail in (True, False):
            staged = helper(restore_mod.STAGE_DATA, payload)
            self.assertEqual(staged.returncode, 0, staged.stderr)
            # Inject a failure after moving the database but before moving uploads.
            fault = 'mv() { case "$1" in */new/uploads) return 1;; esac; command mv "$@"; }\n'
            result = helper((fault if fail else "") + restore_mod.INSTALL_DATA)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((volume / "lost+found").is_dir())
            self.assertFalse((volume / ".pocket-id-restore").exists())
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
