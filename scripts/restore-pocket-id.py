#!/usr/bin/env python3
"""Restore an age-encrypted Pocket ID backup to the cluster.

Decrypts and verifies the archive before mutating the cluster, ensures Cloudflare
enrollment restriction is active during restore, reconciles the Bitwarden
encryption key on fresh rebuilds (via bws), restores /app/data with Argo CD
self-heal safely paused/resumed, reconciles empty terraform/identity state on
fresh rebuilds, and lets the operator choose public access from the terminal.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import getpass
import hashlib
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

NAMESPACE = "pocket-id"
DEPLOYMENT = "pocket-id"
SERVICE = "pocket-id"
SERVICE_PORT = 1411
PVC_NAME = "pocket-id-data"
BITWARDEN_SECRET_NAME = "pocket-id"
K8S_SECRET_NAME = "pocket-id"
ARGOCD_NAMESPACE = "argocd"
ARGOCD_ROOT_APP = "infrastructure"
ARGOCD_POCKET_APP = "pocket-id"
APPROVAL_ANNOTATION = "infrastructure.kurza.nl/enrolled-uid"
ENROLLMENT_WORKFLOW = "pocket-id-enrollment.yml"
DEFAULT_REPOSITORY = "KurzaCationer/infrastructure"
DEFAULT_HELPER_IMAGE = "busybox:1.37.0"
DEFAULT_REQUEST_TIMEOUT = "30s"
DEFAULT_ROLLOUT_TIMEOUT = "300s"
FORMAT_VERSION = 1
SQLITE_HEADER = b"SQLite format 3\x00"


class RestoreError(RuntimeError):
    """Raised when a restore step fails safely."""


def banner(title: str, *lines: str) -> None:
    bar = "=" * 74
    print(f"\n{bar}", flush=True)
    print(title, flush=True)
    for line in lines:
        print(line, flush=True)
    print(f"{bar}\n", flush=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def set_restrictive_permissions(path: Path, is_dir: bool = False) -> None:
    if platform.system() != "Windows":
        os.chmod(path, 0o700 if is_dir else 0o600)


def require_tools(*tools: str) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise RestoreError(f"Required command(s) not found on PATH: {', '.join(missing)}")


def resolve_kubeconfig(explicit: str | None, repo_root: Path) -> Path:
    raw = explicit or os.environ.get("KUBECONFIG") or os.environ.get("KUBECONFIG_PATH")
    path = Path(raw).expanduser() if raw else Path.home() / ".kube" / "kurza-infrastructure.yaml"
    if path.is_file() and path.stat().st_size > 0:
        return path

    if explicit or os.environ.get("KUBECONFIG"):
        raise RestoreError(f"Kubeconfig does not exist or is empty: {path}")

    print(f"Kubeconfig not found at {path}; fetching via scripts/get-kubeconfig...", flush=True)
    env = os.environ.copy()
    env["KUBECONFIG_PATH"] = str(path)
    if platform.system() == "Windows":
        helper = repo_root / "scripts" / "get-kubeconfig.bat"
        cmd = ["cmd.exe", "/c", str(helper)]
    else:
        helper = repo_root / "scripts" / "get-kubeconfig.sh"
        cmd = ["bash", str(helper)]
    result = subprocess.run(cmd, env=env, check=False)
    if result.returncode != 0 or not path.is_file() or path.stat().st_size == 0:
        raise RestoreError(f"Failed to retrieve kubeconfig at {path}")
    return path


class Kubectl:
    def __init__(self, kubeconfig: Path, request_timeout: str = DEFAULT_REQUEST_TIMEOUT):
        self.kubeconfig = kubeconfig
        self.request_timeout = request_timeout

    def base_cmd(self) -> list[str]:
        return [
            "kubectl",
            f"--kubeconfig={self.kubeconfig}",
            f"--request-timeout={self.request_timeout}",
        ]

    def run(
        self,
        *args: str,
        input_bytes: bytes | None = None,
        check: bool = True,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            [*self.base_cmd(), *args],
            input=input_bytes,
            capture_output=capture_output,
            check=False,
        )
        if check and result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip() if result.stderr else ""
            raise RestoreError(f"kubectl {' '.join(args)} failed (exit {result.returncode}): {stderr}")
        return result

    def json(self, *args: str, allow_not_found: bool = False) -> dict[str, Any] | None:
        cmd_args = [*args, "-o", "json"]
        if allow_not_found:
            cmd_args.append("--ignore-not-found")
        result = self.run(*cmd_args)
        raw = result.stdout.strip()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def patch_merge(self, namespace: str, resource: str, patch_obj: dict[str, Any]) -> None:
        self.run(
            "-n",
            namespace,
            "patch",
            resource,
            "--type=merge",
            "-p",
            json.dumps(patch_obj),
        )


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> int:
    dest_resolved = dest_dir.resolve()
    file_count = 0
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            member_path = (dest_resolved / member.name).resolve()
            if member_path != dest_resolved and dest_resolved not in member_path.parents:
                raise RestoreError(f"Unsafe path in archive: {member.name}")
            if member.isdev() or member.isfifo():
                raise RestoreError(f"Unsupported special file in archive: {member.name}")
            if member.issym() or member.islnk():
                link_base = member_path.parent if member.issym() else dest_resolved
                link_target = (link_base / member.linkname).resolve()
                if link_target != dest_resolved and dest_resolved not in link_target.parents:
                    raise RestoreError(f"Unsafe link target in archive: {member.name} -> {member.linkname}")
            if member.isfile():
                file_count += 1
        if sys.version_info >= (3, 12):
            tar.extractall(dest_resolved, filter="data")
        else:
            tar.extractall(dest_resolved)
    return file_count


def is_sqlite_file(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < len(SQLITE_HEADER):
        return False
    with path.open("rb") as handle:
        return handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER


def inspect_sqlite_databases(extracted_dir: Path) -> list[dict[str, Any]]:
    databases: list[dict[str, Any]] = []
    for file_path in sorted(extracted_dir.rglob("*")):
        if not is_sqlite_file(file_path):
            continue
        rel_path = file_path.relative_to(extracted_dir).as_posix()
        uri = file_path.resolve().as_uri() + "?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                rows = conn.execute("PRAGMA integrity_check;").fetchall()
                if rows != [("ok",)]:
                    raise RestoreError(f"SQLite integrity_check failed for {rel_path}: {rows}")
                tables = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
                }
                user_count: int | None = None
                argocd_group_id: str | None = None
                if "users" in tables:
                    user_count = int(conn.execute("SELECT COUNT(*) FROM users;").fetchone()[0])
                if "user_groups" in tables:
                    row = conn.execute(
                        "SELECT id FROM user_groups WHERE name = ? LIMIT 1;",
                        ("argocd-admins",),
                    ).fetchone()
                    if row:
                        argocd_group_id = str(row[0])
        except sqlite3.Error as exc:
            raise RestoreError(f"SQLite inspection failed for {rel_path}: {exc}") from exc

        entry: dict[str, Any] = {
            "path": rel_path,
            "size_bytes": file_path.stat().st_size,
            "sha256": sha256_file(file_path),
            "integrity": "ok",
        }
        if user_count is not None:
            entry["user_count"] = user_count
        if argocd_group_id is not None:
            entry["argocd_admins_group_id"] = argocd_group_id
        databases.append(entry)

    if not databases:
        raise RestoreError("No SQLite database found inside backup data.tar.gz.")
    return databases


def decrypt_and_validate_backup(
    backup_path: Path,
    work_dir: Path,
    allow_empty_db: bool = False,
    max_attempts: int = 3,
) -> tuple[dict[str, Any], dict[str, Any], Path, list[dict[str, Any]]]:
    if not backup_path.is_file():
        raise RestoreError(f"Backup archive not found: {backup_path}")

    banner(
        "STEP 1: DECRYPT & VERIFY BACKUP ARCHIVE",
        f"Archive: {backup_path}",
        "Enter the backup passphrase below.",
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    decrypted_bundle = work_dir / "bundle.tar.gz"
    for attempt in range(1, max_attempts + 1):
        if decrypted_bundle.exists():
            decrypted_bundle.unlink()
        proc = subprocess.run(
            ["age", "-d", "-o", str(decrypted_bundle), str(backup_path)],
            check=False,
        )
        if proc.returncode == 0 and decrypted_bundle.is_file() and decrypted_bundle.stat().st_size > 0:
            break
        remaining = max_attempts - attempt
        if remaining > 0:
            print(f"Decryption failed. Please try again ({remaining} attempt(s) left).\n", flush=True)
        else:
            raise RestoreError("Failed to decrypt backup archive.")

    bundle_dir = work_dir / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    safe_extract_tar(decrypted_bundle, bundle_dir)

    manifest_file = bundle_dir / "manifest.json"
    data_file = bundle_dir / "data.tar.gz"
    secrets_file = bundle_dir / "secrets.json"
    for required in (manifest_file, data_file, secrets_file):
        if not required.is_file():
            raise RestoreError(f"Backup archive is missing {required.name}")

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest.get("format_version") != FORMAT_VERSION:
        raise RestoreError(f"Unsupported backup format_version: {manifest.get('format_version')}")

    fingerprints = manifest.get("fingerprints", {})
    if sha256_file(data_file) != fingerprints.get("data_tar_gz_sha256"):
        raise RestoreError("Backup data.tar.gz SHA-256 mismatch.")
    if sha256_file(secrets_file) != fingerprints.get("secrets_json_sha256"):
        raise RestoreError("Backup secrets.json SHA-256 mismatch.")

    secret_payload = json.loads(secrets_file.read_text(encoding="utf-8"))
    encryption_key = secret_payload.get("encryption_key")
    if not encryption_key:
        raise RestoreError("Backup secrets.json is missing encryption_key.")
    if sha256_bytes(encryption_key.encode("utf-8")) != fingerprints.get("encryption_key_sha256"):
        raise RestoreError("Backup encryption_key SHA-256 mismatch.")

    # BusyBox extracts the original tar, independently of Python's extraction filter.
    with tarfile.open(data_file, "r:gz") as archive:
        for item in archive:
            parts = [part for part in item.name.split("/") if part and part != "."]
            if (not (item.isfile() or item.isdir()) or item.name.startswith("/") or ".." in parts
                    or not parts or parts[0] in {"lost+found", ".pocket-id-restore"}):
                raise RestoreError("Unexpected path or file type in Pocket ID data archive.")

    inspect_dir = work_dir / "inspect"
    inspect_dir.mkdir(parents=True, exist_ok=True)
    if safe_extract_tar(data_file, inspect_dir) != manifest.get("data_files_count"):
        raise RestoreError("File count does not match the backup manifest.")
    sqlite_dbs = inspect_sqlite_databases(inspect_dir)
    if manifest.get("sqlite_databases") and sqlite_dbs != manifest["sqlite_databases"]:
        raise RestoreError("Extracted SQLite databases do not match manifest checksums/metadata.")

    total_users = sum(db.get("user_count", 0) for db in sqlite_dbs if "user_count" in db)
    if total_users == 0 and not allow_empty_db:
        raise RestoreError(
            "Refusing to restore a Pocket ID database with 0 users (use --allow-empty-db to override)."
        )

    return manifest, secret_payload, data_file, sqlite_dbs


def read_k8s_secret_value(secret_obj: dict[str, Any], key: str) -> str | None:
    raw_b64 = secret_obj.get("data", {}).get(key)
    if not raw_b64:
        return None
    return base64.b64decode(raw_b64).decode("utf-8")


def is_pvc_approved(pvc: dict[str, Any]) -> bool:
    metadata = pvc.get("metadata", {})
    uid = metadata.get("uid")
    annotations = metadata.get("annotations") or {}
    return (
        bool(uid)
        and not metadata.get("deletionTimestamp")
        and pvc.get("status", {}).get("phase") == "Bound"
        and annotations.get(APPROVAL_ANNOTATION) == uid
    )


def get_cluster_state(k: Kubectl) -> dict[str, Any]:
    server_proc = k.run("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    api_server = server_proc.stdout.decode("utf-8").strip()

    deploy = k.json("-n", NAMESPACE, "get", "deployment", DEPLOYMENT)
    if not deploy:
        raise RestoreError(f"Deployment {NAMESPACE}/{DEPLOYMENT} not found.")
    containers = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    pocket_containers = [c for c in containers if c.get("name") == "pocket-id"]
    image = pocket_containers[0]["image"] if pocket_containers else containers[0]["image"]

    pvc = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
    if not pvc:
        raise RestoreError(f"PVC {NAMESPACE}/{PVC_NAME} not found.")

    bw_secret = k.json("-n", NAMESPACE, "get", "bitwardensecret", BITWARDEN_SECRET_NAME, allow_not_found=True)
    encryption_bw_id: str | None = None
    if bw_secret:
        for mapping in bw_secret.get("spec", {}).get("map", []):
            if mapping.get("secretKeyName") == "encryption-key":
                encryption_bw_id = mapping.get("bwSecretId")
                break

    k8s_secret = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME, allow_not_found=True)
    current_key = read_k8s_secret_value(k8s_secret, "encryption-key") if k8s_secret else None

    return {
        "api_server": api_server,
        "image": image,
        "pvc": pvc,
        "pvc_uid": pvc["metadata"]["uid"],
        "encryption_bw_id": encryption_bw_id,
        "current_encryption_key_sha256": sha256_bytes(current_key.encode("utf-8")) if current_key else None,
    }


def gh_variable_get(repo: str, name: str, required: bool = True) -> str | None:
    if name in os.environ and os.environ[name].strip():
        return os.environ[name].strip()
    if shutil.which("gh") is None:
        if required:
            raise RestoreError(
                f"Required command 'gh' not found on PATH (or set {name} in environment)."
            )
        return None
    proc = subprocess.run(
        ["gh", "variable", "get", name, "--repo", repo, "--json", "value", "--jq", ".value"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    if required:
        raise RestoreError(f"Could not read GitHub repository variable '{name}' (or set {name} in environment).")
    return None


def dispatch_and_watch_enrollment(repo: str, action: str, claim_uid: str) -> None:
    require_tools("gh")
    request_id = secrets.token_hex(12)
    title = f"Pocket ID {action} {request_id}"
    list_cmd = [
        "gh", "run", "list", "--repo", repo, "--workflow", ENROLLMENT_WORKFLOW,
        "--event", "workflow_dispatch", "--branch", "main",
        "--json", "databaseId,displayTitle,url",
    ]
    run_cmd = [
        "gh", "workflow", "run", ENROLLMENT_WORKFLOW, "--repo", repo, "--ref", "main",
        "-f", f"action={action}", "-f", f"claim_uid={claim_uid}", "-f", f"request_id={request_id}",
    ]
    print(f"Dispatching GitHub Actions workflow {ENROLLMENT_WORKFLOW} (action={action})...", flush=True)
    proc = subprocess.run(run_cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RestoreError(f"Failed to dispatch {ENROLLMENT_WORKFLOW} ({action}): {proc.stderr.strip()}")

    run_id: int | None = None
    run_url = ""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        poll = subprocess.run(list_cmd, capture_output=True, text=True, check=False)
        if poll.returncode == 0 and poll.stdout.strip():
            for item in json.loads(poll.stdout):
                if item["displayTitle"] == title:
                    run_id = int(item["databaseId"])
                    run_url = item.get("url", "")
                    break
        if run_id is not None:
            break
        time.sleep(2)

    if run_id is None:
        raise RestoreError(f"Timed out waiting for dispatched {ENROLLMENT_WORKFLOW} ({action}) run to appear.")

    print(f"Watching workflow run {run_id} ({run_url})...", flush=True)
    watch = subprocess.run(
        ["gh", "run", "watch", str(run_id), "--repo", repo, "--exit-status"],
        check=False,
    )
    if watch.returncode != 0:
        raise RestoreError(
            f"Workflow {ENROLLMENT_WORKFLOW} (action={action}) failed. Inspect logs: {run_url}"
        )


def bws_server_args(repo: str, work_dir: Path) -> list[str]:
    server_url = os.environ.get("BWS_SERVER_URL", "").strip()
    if server_url:
        return ["--server-url", server_url]

    api_url = (
        os.environ.get("BWS_API_URL", "").strip()
        or os.environ.get("BW_API_URL", "").strip()
        or (gh_variable_get(repo, "BWS_API_URL", required=False) or "")
    )
    normalized_api = api_url.rstrip("/")
    if not normalized_api or normalized_api == "https://api.bitwarden.com":
        return []
    if normalized_api == "https://api.bitwarden.eu":
        return ["--server-url", "https://vault.bitwarden.eu"]

    identity_url = (
        os.environ.get("BWS_IDENTITY_API_URL", "").strip()
        or os.environ.get("BW_IDENTITY_API_URL", "").strip()
        or (gh_variable_get(repo, "BWS_IDENTITY_API_URL", required=False) or "")
    )

    cfg_path = work_dir / "bws.config"
    subprocess.run(["bws", "-f", str(cfg_path), "config", "server-api", normalized_api], check=True)
    if identity_url.strip():
        subprocess.run(
            ["bws", "-f", str(cfg_path), "config", "server-identity", identity_url.rstrip("/")],
            check=True,
        )
    set_restrictive_permissions(cfg_path)
    return ["--config-file", str(cfg_path)]


def get_bws_access_token(cached_token: str | None = None) -> str:
    if cached_token:
        return cached_token
    for var in ("BWS_ACCESS_TOKEN", "BW_ACCESS_TOKEN"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    token = getpass.getpass("Enter BWS_ACCESS_TOKEN (Bitwarden Secrets Manager): ").strip()
    if not token:
        raise RestoreError("BWS_ACCESS_TOKEN is required for Bitwarden / Terraform reconciliation.")
    return token


def reconcile_encryption_key(
    k: Kubectl,
    repo: str,
    cluster_state: dict[str, Any],
    backup_encryption_key: str,
    backup_key_sha256: str,
    work_dir: Path,
    bws_token: str | None = None,
) -> str | None:
    if cluster_state["current_encryption_key_sha256"] == backup_key_sha256:
        print("Cluster encryption-key already matches backup.", flush=True)
        return bws_token

    bw_secret_id = cluster_state.get("encryption_bw_id")
    if not bw_secret_id or bw_secret_id == "set-by-bootstrap":
        raise RestoreError(
            "Cluster encryption-key does not match backup, and BitwardenSecret/pocket-id "
            "does not contain a resolved encryption-key UUID."
        )

    banner(
        "ENCRYPTION KEY MISMATCH DETECTED (FRESH REBUILD)",
        f"Updating Bitwarden secret {bw_secret_id} to match the backed-up key",
        "and waiting for sm-operator to resync Secret/pocket-id before restoring data.",
    )
    require_tools("bws")
    token = get_bws_access_token(bws_token)
    extra_args = bws_server_args(repo, work_dir)
    env = os.environ.copy()
    env["BWS_ACCESS_TOKEN"] = token

    edit_proc = subprocess.run(
        [
            "bws",
            *extra_args,
            "secret",
            "edit",
            "--output",
            "none",
            "--value",
            backup_encryption_key,
            bw_secret_id,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if edit_proc.returncode != 0:
        raise RestoreError(
            f"bws secret edit failed for {bw_secret_id} (exit {edit_proc.returncode}): "
            f"{edit_proc.stderr.strip()}"
        )
    print(f"Updated Bitwarden secret {bw_secret_id}. Triggering Kubernetes Secret resync...", flush=True)

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    k.run(
        "-n",
        NAMESPACE,
        "annotate",
        "bitwardensecret",
        BITWARDEN_SECRET_NAME,
        f"backup.kurza.nl/resync-at={now_iso}",
        "--overwrite",
        check=False,
    )
    k.run("-n", NAMESPACE, "delete", "secret", K8S_SECRET_NAME, "--ignore-not-found=true")

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        sec = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME, allow_not_found=True)
        if sec:
            synced_key = read_k8s_secret_value(sec, "encryption-key")
            synced_api_key = read_k8s_secret_value(sec, "api-key")
            if synced_key and synced_api_key and sha256_bytes(synced_key.encode("utf-8")) == backup_key_sha256:
                print("Verified Secret/pocket-id now contains the matching encryption-key.", flush=True)
                return token
        time.sleep(3)

    raise RestoreError(
        "Timed out waiting for sm-operator to resync Secret/pocket-id with the updated encryption-key. "
        "Aborting before touching /app/data."
    )


def wait_for_zero_pocket_pods(k: Kubectl, timeout_seconds: int = 180) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        pods = k.json("-n", NAMESPACE, "get", "pods", "-l", f"app={DEPLOYMENT}")
        items = pods.get("items", []) if pods else []
        if not items:
            return
        time.sleep(2)
    raise RestoreError("Timed out waiting for Pocket ID pods to terminate.")


def get_argocd_automated_sync(k: Kubectl, app_name: str) -> tuple[bool, Any]:
    app = k.json("-n", ARGOCD_NAMESPACE, "get", "application", app_name, allow_not_found=True)
    if not app:
        return False, None
    automated = app.get("spec", {}).get("syncPolicy", {}).get("automated")
    return True, automated


def set_argocd_automated_sync(k: Kubectl, app_name: str, automated: Any) -> None:
    k.patch_merge(
        ARGOCD_NAMESPACE,
        f"application/{app_name}",
        {"spec": {"syncPolicy": {"automated": automated}}},
    )


class RestoreProgress:
    safe_to_resume = True


@contextlib.contextmanager
def quiesce_pocket_id(k: Kubectl, rollout_timeout: str = DEFAULT_ROLLOUT_TIMEOUT):
    root_exists, root_auto = get_argocd_automated_sync(k, ARGOCD_ROOT_APP)
    app_exists, app_auto = get_argocd_automated_sync(k, ARGOCD_POCKET_APP)
    deploy = k.json("-n", NAMESPACE, "get", "deployment", DEPLOYMENT)
    if not deploy:
        raise RestoreError(f"Deployment {NAMESPACE}/{DEPLOYMENT} not found.")
    original_replicas = deploy.get("spec", {}).get("replicas", 1)
    target_replicas = original_replicas if isinstance(original_replicas, int) and original_replicas > 0 else 1

    progress = RestoreProgress()
    paused_root = False
    paused_app = False
    scaled_down = False
    interrupted = False
    previous_handlers: dict[int, Any] = {}

    def handle_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = True
        raise KeyboardInterrupt(f"Interrupted by signal {signum}")

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, handle_signal)

    try:
        if root_exists and root_auto is not None:
            print(f"Pausing Argo CD automated sync on {ARGOCD_NAMESPACE}/{ARGOCD_ROOT_APP}...", flush=True)
            set_argocd_automated_sync(k, ARGOCD_ROOT_APP, None)
            paused_root = True

        if app_exists and app_auto is not None:
            print(f"Pausing Argo CD automated sync on {ARGOCD_NAMESPACE}/{ARGOCD_POCKET_APP}...", flush=True)
            set_argocd_automated_sync(k, ARGOCD_POCKET_APP, None)
            paused_app = True

        print(f"Scaling {NAMESPACE}/deployment/{DEPLOYMENT} to 0 before restoring /app/data...", flush=True)
        k.run("-n", NAMESPACE, "scale", f"deployment/{DEPLOYMENT}", "--replicas=0")
        scaled_down = True
        wait_for_zero_pocket_pods(k)
        print("Pocket ID stopped cleanly.", flush=True)

        yield progress
    finally:
        if not progress.safe_to_resume:
            for sig, prev in previous_handlers.items():
                signal.signal(sig, prev)
            raise RestoreError(
                "Could not confirm a consistent volume and key. Pocket ID remains stopped "
                "with automated sync paused. Check the restore workspace before resuming."
            )
        resume_errors: list[str] = []

        if scaled_down:
            try:
                print(
                    f"Resuming {NAMESPACE}/deployment/{DEPLOYMENT} (replicas={target_replicas})...",
                    flush=True,
                )
                k.run("-n", NAMESPACE, "scale", f"deployment/{DEPLOYMENT}", f"--replicas={target_replicas}")
            except Exception as exc:  # noqa: BLE001
                resume_errors.append(f"scale deployment back up: {exc}")

        if paused_app:
            try:
                print(f"Re-enabling Argo CD automated sync on {ARGOCD_NAMESPACE}/{ARGOCD_POCKET_APP}...", flush=True)
                set_argocd_automated_sync(k, ARGOCD_POCKET_APP, app_auto)
            except Exception as exc:  # noqa: BLE001
                resume_errors.append(f"re-enable {ARGOCD_POCKET_APP} auto-sync: {exc}")

        if paused_root:
            try:
                print(f"Re-enabling Argo CD automated sync on {ARGOCD_NAMESPACE}/{ARGOCD_ROOT_APP}...", flush=True)
                set_argocd_automated_sync(k, ARGOCD_ROOT_APP, root_auto)
            except Exception as exc:  # noqa: BLE001
                resume_errors.append(f"re-enable {ARGOCD_ROOT_APP} auto-sync: {exc}")

        if scaled_down and not resume_errors:
            try:
                print("Waiting for Pocket ID rollout to become healthy...", flush=True)
                k.run(
                    "-n",
                    NAMESPACE,
                    "rollout",
                    "status",
                    f"deployment/{DEPLOYMENT}",
                    f"--timeout={rollout_timeout}",
                )
                print("Running Pocket ID healthcheck...", flush=True)
                k.run("-n", NAMESPACE, "exec", f"deploy/{DEPLOYMENT}", "--", "/app/pocket-id", "healthcheck")
                print("Pocket ID is back online and healthy.", flush=True)
            except Exception as exc:  # noqa: BLE001
                resume_errors.append(f"verify restored Pocket ID health: {exc}")

        for sig, prev in previous_handlers.items():
            signal.signal(sig, prev)

        if resume_errors:
            print(
                "WARNING: Errors while resuming Pocket ID / Argo CD:\n  - "
                + "\n  - ".join(resume_errors),
                file=sys.stderr,
                flush=True,
            )
            if not interrupted:
                raise RestoreError("Failed to cleanly resume service: " + "; ".join(resume_errors))


def helper_pod_manifest(pod_name: str, helper_image: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": NAMESPACE,
            "labels": {
                "app.kubernetes.io/managed-by": "pocket-id-restore-script",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 1000,
                "runAsGroup": 1000,
                "fsGroup": 1000,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "helper",
                    "image": helper_image,
                    "command": ["sh", "-c", "trap 'exit 0' TERM INT; while true; do sleep 1; done"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {
                            "name": "data",
                            "mountPath": "/app/data",
                            "readOnly": False,
                        }
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "data",
                    "persistentVolumeClaim": {"claimName": PVC_NAME},
                }
            ],
        },
    }


# All moves stay on the same filesystem. A leftover workspace signals an
# interrupted restore and must never be treated as application data.
STAGE_DATA = r"""
set -eu
cd /app/data
umask 077
mkdir .pocket-id-restore
trap 'rm -rf .pocket-id-restore' EXIT
mkdir .pocket-id-restore/new .pocket-id-restore/old
cat > .pocket-id-restore/archive
echo "$1  .pocket-id-restore/archive" | sha256sum -c -
tar -xzpf .pocket-id-restore/archive -C .pocket-id-restore/new
rm .pocket-id-restore/archive
trap - EXIT
"""

INSTALL_DATA = r"""
set -eu
cd /app/data
work=./.pocket-id-restore
move_entries() {
    for entry in "$1"/.[!.]* "$1"/..?* "$1"/*; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        case "$entry" in ./lost+found|./.pocket-id-restore) continue ;; esac
        mv "$entry" "$2/" || return 1
    done
}
test -d "$work/old" && test -d "$work/new" || exit 1
if move_entries . "$work/old"; then
    if move_entries "$work/new" .; then
        rm -rf "$work"
        echo installed
        exit 0
    fi
    move_entries . "$work/new" || exit 1
fi
move_entries "$work/old" . || exit 1
rm -rf "$work"
echo rolled-back
"""


@contextlib.contextmanager
def stage_data_volume(k: Kubectl, data_tar_gz: Path, helper_image: str, digest: str):
    pod_name = f"pocket-id-restore-{secrets.token_hex(4)}"
    manifest = helper_pod_manifest(pod_name, helper_image)
    try:
        print(f"Starting temporary restore pod {NAMESPACE}/{pod_name}...", flush=True)
        k.run("create", "-f", "-", input_bytes=json.dumps(manifest).encode("utf-8"))
        k.run("-n", NAMESPACE, "wait", "--for=condition=Ready", f"pod/{pod_name}", "--timeout=120s")

        print("Staging and checking archive before replacing any files...", flush=True)
        with data_tar_gz.open("rb") as in_file:
            proc = subprocess.run(
                [*k.base_cmd(), "-n", NAMESPACE, "exec", "-i", pod_name, "--",
                 "sh", "-c", STAGE_DATA, "stage", digest],
                stdin=in_file,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RestoreError(f"Staging failed. Original files untouched. {err}")
        yield pod_name
    finally:
        print(f"Removing temporary restore pod {NAMESPACE}/{pod_name}...", flush=True)
        k.run(
            "-n",
            NAMESPACE,
            "delete",
            "pod",
            pod_name,
            "--ignore-not-found=true",
            "--wait=true",
            "--timeout=60s",
            check=False,
        )


def find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def port_forward_pocket_id(k: Kubectl):
    local_port = find_free_local_port()
    proc = subprocess.Popen(
        [*k.base_cmd(), "-n", NAMESPACE, "port-forward", f"svc/{SERVICE}", f"{local_port}:{SERVICE_PORT}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", errors="replace").strip() if proc.stderr else ""
                raise RestoreError(f"kubectl port-forward exited early: {err}")
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                    ready = True
                    break
            except OSError:
                time.sleep(0.5)
        if not ready:
            raise RestoreError("Timed out waiting for kubectl port-forward to Pocket ID.")
        yield f"http://127.0.0.1:{local_port}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def pocket_api_request(
    base_url: str, api_key: str, method: str, path: str, *, allow_missing: bool = False,
) -> Any:
    req = Request(
        f"{base_url}{path}",
        method=method,
        headers={"X-API-Key": api_key, "Accept": "application/json"},
    )
    try:
        with urlopen(req, timeout=20) as resp:
            raw = resp.read()
            if method == "DELETE":
                return None
            return json.loads(raw)
    except HTTPError as exc:
        if allow_missing and method == "GET" and exc.code == 404:
            return None
        raise RestoreError(f"Pocket ID {method} {path} returned HTTP {exc.code}.") from None
    except (URLError, OSError, ValueError) as exc:
        raise RestoreError(f"Pocket ID {method} {path} failed ({type(exc).__name__}).") from None


def import_admin_group(identity_dir: Path, base_url: str, api_key: str, group_id: str) -> None:
    # Use the initialized identity backend and lock file, but configure just
    # the Pocket ID provider through the private port-forward during import.
    config = """
terraform {
  required_providers {
    pocketid = { source = "irashack/pocketid" }
  }
}
provider "pocketid" {}
resource "pocketid_group" "argocd_admins" {
  name          = "argocd-admins"
  friendly_name = "Argo CD administrators"
}
"""
    with tempfile.TemporaryDirectory(prefix="pocket-id-import-") as tmp:
        (Path(tmp) / "main.tf").write_text(config, encoding="utf-8")
        result = subprocess.run(
            ["terraform", f"-chdir={identity_dir}", "import", "-input=false", "-no-color",
             f"-config={tmp}", "pocketid_group.argocd_admins", group_id],
            env={**os.environ, "POCKETID_BASE_URL": base_url, "POCKETID_API_TOKEN": api_key,
                 "TF_LOG": "OFF", "TF_LOG_PROVIDER": "OFF"},
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode:
        error = result.stderr.strip().replace(api_key, "[redacted]")
        raise RestoreError(f"Terraform group import failed. Argo CD client unchanged.\n{error}")
    print("Imported pocketid_group.argocd_admins successfully.", flush=True)


def identity_resources(identity_dir: Path) -> set[str]:
    result = subprocess.run(
        ["terraform", f"-chdir={identity_dir}", "state", "list"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RestoreError(f"terraform/identity state list failed: {result.stderr.strip()}")
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def reconcile_identity_for_fresh_rebuild(
    k: Kubectl,
    repo_root: Path,
    repo: str,
    sqlite_dbs: list[dict[str, Any]],
) -> None:
    require_tools("terraform", "gh")
    state_bucket = gh_variable_get(repo, "TF_STATE_BUCKET", required=True)
    aws_region = gh_variable_get(repo, "AWS_REGION", required=True)
    assert state_bucket and aws_region

    identity_dir = repo_root / "terraform" / "identity"
    print("Checking terraform/identity remote state...", flush=True)
    init_proc = subprocess.run(
        [
            "terraform",
            f"-chdir={identity_dir}",
            "init",
            "-reconfigure",
            "-input=false",
            f"-backend-config=bucket={state_bucket}",
            f"-backend-config=region={aws_region}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RestoreError(f"terraform/identity init failed: {init_proc.stderr.strip()}")

    tracked = identity_resources(identity_dir)
    has_group = "pocketid_group.argocd_admins" in tracked
    has_client = "pocketid_client.argocd" in tracked

    if has_group and has_client:
        print("Identity Terraform state already tracks argocd-admins and argocd client.", flush=True)
        return

    banner("RECONCILING FRESH-REBUILD TERRAFORM IDENTITY STATE")
    k8s_secret = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME)
    api_key = read_k8s_secret_value(k8s_secret, "api-key") if k8s_secret else None
    if not api_key:
        raise RestoreError(f"Secret {NAMESPACE}/{K8S_SECRET_NAME} is missing api-key.")

    # A missing state entry is not enough to identify a client by display name.
    # Pocket ID v3 uses the client ID directly under /api/admin/clients.
    client_path = "/api/admin/clients/argocd"
    with port_forward_pocket_id(k) as local_base:
        if not has_group:
            groups = pocket_api_request(local_base, api_key, "GET", "/api/admin/user-groups?search=argocd-admins")
            items = groups.get("data") if isinstance(groups, dict) else None
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise RestoreError("Unexpected Pocket ID group response. No client changes made.")
            matches = [g.get("id") for g in items if g.get("name") == "argocd-admins"]
            if len(matches) != 1 or not matches[0]:
                raise RestoreError("Expected one restored argocd-admins group. No client changes made.")
            group_id = matches[0]
            if any(db.get("argocd_admins_group_id") not in (None, group_id) for db in sqlite_dbs):
                raise RestoreError("Running admin group does not match the archive. No client changes made.")
            import_admin_group(identity_dir, local_base, api_key, group_id)

        if not has_client:
            client = pocket_api_request(local_base, api_key, "GET", client_path, allow_missing=True)
            if client is None:
                print("No restored argocd client found. Terraform can create it at release.", flush=True)
                return
            if not isinstance(client, dict) or client.get("id") != "argocd" or client.get("name") != "Argo CD":
                raise RestoreError("Unexpected Pocket ID client. Refusing to remove it.")
            print("The restored argocd client is absent from Terraform state. Removing it interrupts SSO "
                  "until release recreates it with a new secret.", flush=True)
            if input("Type 'replace' to remove this client now: ").strip() != "replace":
                raise RestoreError("Client unchanged. Resume later with --resume-identity.")
            # The operator may have paused while another apply picked up the client.
            current = identity_resources(identity_dir)
            if "pocketid_group.argocd_admins" not in current or "pocketid_client.argocd" in current:
                raise RestoreError("Unexpected identity state before replacement. Client unchanged.")
            if pocket_api_request(local_base, api_key, "GET", client_path) != client:
                raise RestoreError("The argocd client changed during confirmation. Client unchanged.")
            pocket_api_request(local_base, api_key, "DELETE", client_path)
            print("Removed the restored argocd client. Release will recreate it.", flush=True)


def check(ok: bool, label: str) -> None:
    if not ok:
        raise RestoreError("FAIL - " + label)
    print("PASS - " + label, flush=True)


def read_state(layer: str) -> dict:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["terraform", f"-chdir={root / 'terraform' / layer}", "state", "pull"],
        capture_output=True, timeout=60, check=False,
        env={**os.environ, "TF_LOG": "OFF", "CHECKPOINT_DISABLE": "1"},
    )
    check(result.returncode == 0 and result.stdout.strip(), layer + " state readable")
    return {(r["type"], r["name"]): r["instances"][0]["attributes"]
            for r in json.loads(result.stdout)["resources"]
            if r["mode"] == "managed" and not r.get("module") and len(r["instances"]) == 1}


def compare_identity(manifest: dict, payload: dict, dbs: list[dict]) -> None:
    key = read_state("bootstrap")["bitwarden-secrets_secret", "pocket_id_encryption"]
    check(key["value"] and key["value"] == payload["encryption_key"], "Encryption key matches bootstrap state")
    check(key["id"] and key["id"] == manifest["bitwarden_refs"]["encryption_key_secret_id"],
          "Bitwarden key reference matches")
    identity = read_state("identity")
    group = identity["pocketid_group", "argocd_admins"]
    check(group["id"] and any(d.get("argocd_admins_group_id") == group["id"] for d in dbs),
          "Restored admin group matches identity state")
    client = identity["pocketid_client", "argocd"]
    oidc = payload.get("argocd_oidc_client_secret")
    check(oidc and client["client_id"] == "argocd" and
          oidc == client["client_secret"] == identity["bitwarden-secrets_secret", "argocd_client"]["value"]
          == identity["kubernetes_secret_v1", "argocd_oidc"]["data"]["client-secret"],
          "OIDC secret matches client, Bitwarden and Kubernetes records in identity state")


def verify_only(archive: Path) -> None:
    require_tools("age", "terraform")
    if not archive.is_file() or any((parent / ".git").exists() for parent in archive.parents):
        raise RestoreError("Choose an existing encrypted archive outside Git.")
    digest = sha256_file(archive)
    with tempfile.TemporaryDirectory(prefix="pocket-id-drill-") as tmp:
        folder = Path(tmp)
        manifest, payload, _, dbs = decrypt_and_validate_backup(archive, folder)
        try:
            compare_identity(manifest, payload, dbs)
        except (KeyError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            raise RestoreError("Could not verify the expected bootstrap and identity state records.") from exc
    check(not folder.exists() and digest == sha256_file(archive),
          "Temporary data removed and encrypted archive unchanged")
    now = dt.datetime.now(dt.timezone.utc)
    receipt = archive.with_name(archive.name + "." + now.strftime("%Y%m%dT%H%M%SZ") + ".verified.json")
    with os.fdopen(os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
        json.dump({"archive": archive.name, "sha256": digest, "created_utc": manifest["created_at_utc"],
                   "verified_utc": now.isoformat(), "image": manifest["pocket_id_image"],
                   "verified": ["local extraction", "SQLite", "bootstrap key and reference",
                                "identity state admin group", "OIDC secret"]}, f, indent=2)
    print("LOCAL RESTORE VERIFIED - private receipt saved beside archive")


def check_claim(pvc: dict[str, Any] | None, expected_uid: str) -> None:
    meta = (pvc or {}).get("metadata", {})
    if not expected_uid or meta.get("uid") != expected_uid or meta.get("deletionTimestamp"):
        raise RestoreError("Pocket ID claim missing, replaced or being deleted. Stopping.")
    if pvc.get("status", {}).get("phase") != "Bound":
        raise RestoreError("Pocket ID claim must be bound.")


def restrict_access(k: Kubectl, repo: str, uid: str) -> None:
    # The workflow verifies the Cloudflare rule and tests both URLs from the runner.
    dispatch_and_watch_enrollment(repo, action="restrict", claim_uid=uid)
    claim = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
    check_claim(claim, uid)
    if (claim["metadata"].get("annotations") or {}).get(APPROVAL_ANNOTATION):
        raise RestoreError("PVC approval still present after restrict workflow.")


def publish(k: Kubectl, repo: str, uid: str, action: str = "release") -> None:
    check_claim(k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME), uid)
    dispatch_and_watch_enrollment(repo, action=action, claim_uid=uid)
    claim = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
    check_claim(claim, uid)
    if not is_pvc_approved(claim):
        raise RestoreError("Workflow finished without approving the selected claim.")


def should_release(args: argparse.Namespace) -> bool:
    if args.keep_restricted:
        return False
    if args.release:
        return True
    try:
        answer = input("Restore healthy. Allow public access to Pocket ID now? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Decrypt, verify, and restore an age-encrypted Pocket ID backup.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("backup_file", nargs="?", help="Path to the .tar.gz.age backup archive.")
    mode.add_argument("--resume-identity", action="store_true",
                      help="Reconcile Argo CD identity after a successful volume restore. Never rewrites the volume.")
    mode.add_argument("--restrict-only", action="store_true", help="Restrict access without restoring data.")
    mode.add_argument("--release-only", action="store_true", help="Release the current restriction without restoring data.")
    mode.add_argument("--adopt-only", action="store_true", help="Adopt an existing public installation without restoring data.")
    parser.add_argument("--kubeconfig", help="Path to cluster kubeconfig.")
    parser.add_argument(
        "--repository",
        default=os.environ.get("REPOSITORY", DEFAULT_REPOSITORY),
        help=f"GitHub repository for enrollment workflow and variables (default: {DEFAULT_REPOSITORY}).",
    )
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--verify-only", action="store_true", help="Check locally against Terraform state without cluster access.")
    access.add_argument("--release", action="store_true", help="Release after a healthy restore without asking.")
    access.add_argument(
        "--keep-restricted",
        action="store_true",
        help="Leave Cloudflare enrollment restriction enabled after restore instead of running release.",
    )
    parser.add_argument(
        "--skip-identity-reconcile",
        action="store_true",
        help="Skip fresh-rebuild terraform/identity state check and reconciliation.",
    )
    parser.add_argument(
        "--allow-empty-db",
        action="store_true",
        help="Allow restoring a backup whose SQLite database has 0 users.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive restore confirmation prompt (still prompts for age passphrase).",
    )
    parser.add_argument(
        "--helper-image",
        default=DEFAULT_HELPER_IMAGE,
        help=f"Temporary pod image used to write /app/data (default: {DEFAULT_HELPER_IMAGE}).",
    )
    parser.add_argument("--request-timeout", default=DEFAULT_REQUEST_TIMEOUT)
    parser.add_argument("--rollout-timeout", default=DEFAULT_ROLLOUT_TIMEOUT)
    args = parser.parse_args(argv)
    if args.verify_only and (not args.backup_file or args.allow_empty_db or args.yes or args.skip_identity_reconcile):
        parser.error("--verify-only requires an archive and cannot be combined with restore overrides")
    if args.resume_identity and (args.allow_empty_db or args.yes or args.skip_identity_reconcile):
        parser.error("--resume-identity cannot be combined with restore overrides")
    if not args.backup_file and not args.resume_identity and (args.keep_restricted or args.release):
        parser.error("--release and --keep-restricted require an archive or --resume-identity")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verify_only:
        verify_only(Path(args.backup_file).expanduser().resolve())
        return 0
    repo_root = Path(__file__).resolve().parents[1]
    require_tools("kubectl", "gh")
    kubeconfig = resolve_kubeconfig(args.kubeconfig, repo_root)
    k = Kubectl(kubeconfig, request_timeout=args.request_timeout)

    if args.resume_identity:
        claim = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
        uid = (claim or {}).get("metadata", {}).get("uid", "")
        check_claim(claim, uid)
        if is_pvc_approved(claim):
            raise RestoreError("Claim already approved. Resume is for interrupted, restricted restores only.")
        banner("RESUME IDENTITY ONLY", f"Kubeconfig: {kubeconfig}", f"Target PVC UID: {uid}",
               "The database, encryption key and volume will not be restored again.")
        if input("Type 'resume' to restrict access and reconcile identity: ").strip() != "resume":
            raise RestoreError("Cancelled by operator.")
        restrict_access(k, args.repository, uid)
        k.run("-n", NAMESPACE, "exec", f"deploy/{DEPLOYMENT}", "--", "/app/pocket-id", "healthcheck")
        reconcile_identity_for_fresh_rebuild(k, repo_root, args.repository, [])
        if should_release(args):
            publish(k, args.repository, uid)
            print("Identity reconciliation complete. Public access enabled.")
        else:
            print("Access restricted. Run restore-pocket-id.py --release-only when ready to provision SSO.")
        return 0

    if not args.backup_file:
        action = "restrict" if args.restrict_only else "adopt" if args.adopt_only else "release"
        claim = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
        uid = (claim or {}).get("metadata", {}).get("uid", "")
        check_claim(claim, uid)
        banner("POCKET ID ACCESS", f"Kubeconfig: {kubeconfig}", f"Target PVC UID: {uid}")
        if input(f"Type '{action}' to {action} access for this claim: ").strip() != action:
            raise RestoreError("Cancelled by operator.")
        if args.restrict_only:
            restrict_access(k, args.repository, uid)
            print("Public access restricted.")
        else:
            publish(k, args.repository, uid, action)
            print("Public access approved. No backup was restored.")
        return 0

    require_tools("age")
    backup_path = Path(args.backup_file).expanduser().resolve()
    work_dir = Path(tempfile.mkdtemp(prefix="pocket-id-restore-"))
    set_restrictive_permissions(work_dir, is_dir=True)
    try:
        manifest, secret_payload, data_tar_gz, sqlite_dbs = decrypt_and_validate_backup(
            backup_path,
            work_dir,
            allow_empty_db=args.allow_empty_db,
        )

        cluster_state = get_cluster_state(k)
        uid = cluster_state["pvc_uid"]
        check_claim(cluster_state["pvc"], uid)
        backup_key = secret_payload["encryption_key"]
        backup_key_sha256 = manifest["fingerprints"]["encryption_key_sha256"]
        key_matches = cluster_state["current_encryption_key_sha256"] == backup_key_sha256
        total_users = sum(db.get("user_count", 0) for db in sqlite_dbs if "user_count" in db)

        summary_lines = [
            f"Backup archive:    {backup_path}",
            f"Backup timestamp:  {manifest['created_at_utc']}",
            f"Backup image:      {manifest['pocket_id_image']}",
            f"Cluster image:     {cluster_state['image']}",
            f"Target cluster:    {cluster_state['api_server']}",
            f"Target PVC UID:    {cluster_state['pvc_uid']}",
            f"SQLite DBs:        {len(sqlite_dbs)} (integrity=ok, users={total_users})",
            "WAF:              Restrict and verify before writing data",
            f"Encryption key:    {'MATCH' if key_matches else 'MISMATCH (will update Bitwarden secret via bws)'}",
            "Post-restore WAF:  " + ("KEEP RESTRICTED" if args.keep_restricted else
                                    "RELEASE" if args.release else "ASK AFTER HEALTH CHECK"),
        ]
        if manifest["pocket_id_image"] != cluster_state["image"]:
            summary_lines.append("")
            summary_lines.append(
                f"WARNING: Image version differs ({manifest['pocket_id_image']} -> {cluster_state['image']})."
            )
        banner("RESTORE PLAN", *summary_lines)

        if not args.yes:
            confirmation = input("Type 'restore' to overwrite /app/data on this cluster: ").strip()
            if confirmation != "restore":
                raise RestoreError("Restore cancelled by operator.")

        restrict_access(k, args.repository, uid)

        with quiesce_pocket_id(k, rollout_timeout=args.rollout_timeout) as progress:
            check_claim(k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME), uid)
            with stage_data_volume(k, data_tar_gz, args.helper_image, manifest["fingerprints"]["data_tar_gz_sha256"]) as pod:
                progress.safe_to_resume = key_matches
                reconcile_encryption_key(
                    k=k,
                    repo=args.repository,
                    cluster_state=cluster_state,
                    backup_encryption_key=backup_key,
                    backup_key_sha256=backup_key_sha256,
                    work_dir=work_dir,
                )
                progress.safe_to_resume = False
                result = k.run("-n", NAMESPACE, "exec", pod, "--", "sh", "-c", INSTALL_DATA)
                if result.stdout.strip() == b"rolled-back":
                    progress.safe_to_resume = key_matches
                    raise RestoreError("Installation failed. Original files restored.")
                if result.stdout.strip() != b"installed":
                    raise RestoreError("Unknown installation result.")
                progress.safe_to_resume = True

        if not args.skip_identity_reconcile:
            reconcile_identity_for_fresh_rebuild(
                k=k,
                repo_root=repo_root,
                repo=args.repository,
                sqlite_dbs=sqlite_dbs,
            )

        released = should_release(args)
        if released:
            publish(k, args.repository, uid)

        banner(
            "RESTORE COMPLETE",
            f"Restored backup:  {manifest['created_at_utc']} ({manifest['pocket_id_image']})",
            f"Target cluster:   {cluster_state['api_server']}",
            "Public access enabled." if released else
            "Restricted to operator IPs. Run restore-pocket-id.py --release-only to release later.",
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RestoreError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nAborted by user.", file=sys.stderr)
        raise SystemExit(130)
