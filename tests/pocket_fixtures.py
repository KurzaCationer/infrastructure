"""Shared fixtures for the Pocket ID library, backup, restore and identity tests."""

import base64
import contextlib
import importlib.util
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pocket  # noqa: E402


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup_mod = load_script("backup_pocket_id", "backup-pocket-id.py")
restore_mod = load_script("restore_pocket_id", "restore-pocket-id.py")

TEST_KEY = "super-secret-64-char-encryption-key-value"
TEST_IMAGE = "ghcr.io/pocket-id/pocket-id:v3.2.0"
GROUP_ID = "grp-argocd-123"
SECRET_KEY = ("-n", "pocket-id", "get", "secret", "pocket-id")
HEALTHCHECK = ("-n", "pocket-id", "exec", "deploy/pocket-id", "--", "/app/pocket-id", "healthcheck")


def b64(value):
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def create_sample_sqlite(db_path, user_count=1):
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL);")
        conn.execute("CREATE TABLE user_groups (id TEXT PRIMARY KEY, name TEXT NOT NULL);")
        conn.executemany("INSERT INTO users VALUES (?, ?);", [(f"u-{i}", f"admin-{i}") for i in range(user_count)])
        conn.execute("INSERT INTO user_groups VALUES (?, 'argocd-admins');", (GROUP_ID,))
        conn.commit()


def build_bundle(
    work_dir, *, user_count=1, encryption_key=TEST_KEY, oidc_secret="oidc-client-secret-value",
    extra_member=None, bad_data_sha=False,
):
    """Build an unencrypted backup bundle; pair it with fake_age() to stand in for `age`."""
    data_src = work_dir / "data-src"
    (data_src / "uploads").mkdir(parents=True, exist_ok=True)
    create_sample_sqlite(data_src / "pocket-id.db", user_count=user_count)
    (data_src / "uploads" / "avatar.txt").write_text("avatar-bytes", encoding="utf-8")

    data_tar = work_dir / "data.tar.gz"
    with tarfile.open(data_tar, "w:gz") as tar:
        tar.add(data_src / "pocket-id.db", arcname="./pocket-id.db")
        tar.add(data_src / "uploads" / "avatar.txt", arcname="./uploads/avatar.txt")
        if extra_member:
            info = tarfile.TarInfo(extra_member[0])
            info.size = len(extra_member[1])
            tar.addfile(info, io.BytesIO(extra_member[1]))

    secrets_path = work_dir / "secrets.json"
    secrets_path.write_text(
        json.dumps({"encryption_key": encryption_key, "argocd_oidc_client_secret": oidc_secret}), encoding="utf-8"
    )
    manifest = {
        "format_version": 1, "created_at_utc": "2026-12-17T04:00:00Z",
        "cluster_api_server": "https://100.64.0.1:6443", "pocket_id_image": TEST_IMAGE,
        "namespace": "pocket-id", "pvc_name": "pocket-id-data", "pvc_uid": "pvc-uid-1111",
        "ssm_refs": {
            "encryption_key_parameter_name": "/kurza-infrastructure/identity/pocket-id-encryption-key",
            "api_key_parameter_name": "/kurza-infrastructure/identity/pocket-id-provisioning-api-key",
        },
        "data_files_count": 2 + int(extra_member is not None),
        "sqlite_databases": pocket.inspect_sqlite_databases(data_src),
        "fingerprints": {
            "data_tar_gz_sha256": "0" * 64 if bad_data_sha else pocket.sha256_file(data_tar),
            "secrets_json_sha256": pocket.sha256_file(secrets_path),
            "encryption_key_sha256": pocket.sha256_bytes(encryption_key.encode("utf-8")),
            "argocd_oidc_client_secret_sha256": (
                pocket.sha256_bytes(oidc_secret.encode("utf-8")) if oidc_secret else None
            ),
        },
    }
    manifest_path = work_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    bundle_path = work_dir / "backup.tar.gz.age"
    backup_mod.create_bundle_archive(bundle_path, data_tar, manifest_path, secrets_path)
    return bundle_path, manifest


def fake_age(*, fail_first=0):
    """subprocess.run stand-in for `age -d`: copies input to output after `fail_first` failures."""
    calls = 0

    def run(cmd, check=False):
        nonlocal calls
        calls += 1
        if calls <= fail_first:
            return subprocess.CompletedProcess(cmd, returncode=1)
        shutil.copyfile(cmd[-1], cmd[cmd.index("-o") + 1])
        return subprocess.CompletedProcess(cmd, returncode=0)

    return run


class FakeKubectl(pocket.Kubectl):
    """Records every kubectl call in order; list responses are consumed one call at a time."""

    def __init__(self, responses=None):
        super().__init__(Path("fake"))
        self.events = []
        self.responses = {k: list(v) if isinstance(v, list) else v for k, v in (responses or {}).items()}

    @property
    def calls(self):
        return [e for e in self.events if e[0] != "patch"]

    @property
    def patches(self):
        return [e[1:] for e in self.events if e[0] == "patch"]

    def base_cmd(self):
        return ["kubectl", "--kubeconfig=fake"]

    def run(self, *args, input_bytes=None, check=True, capture_output=True):
        self.events.append(args)
        return subprocess.CompletedProcess(["kubectl", *args], 0, b"", b"")

    def json(self, *args, allow_not_found=False):
        self.events.append(args)
        if args not in self.responses:
            raise AssertionError(f"Unexpected kubectl json call: {args}")
        val = self.responses[args]
        return (val.pop(0) if val else None) if isinstance(val, list) else val

    def patch_merge(self, namespace, resource, patch_obj):
        self.events.append(("patch", namespace, resource, patch_obj))


class PocketTestCase(unittest.TestCase):
    """Silences script output and provides a per-test temporary directory as `self.tmp`."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pocket-id-test-")))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def make_bundle(self, name="build", **kwargs):
        return build_bundle(self.tmp / name, **kwargs)
