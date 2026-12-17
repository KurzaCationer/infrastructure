#!/usr/bin/env python3
"""Create and verify an encrypted off-cluster backup of Pocket ID.

Captures the complete /app/data volume after cleanly quiescing Pocket ID
(including both Argo CD self-heal layers), bundles the matching encryption key,
Argo CD OIDC client secret, and integrity metadata, encrypts with age (-p),
and round-trip verifies decryption, SHA-256 checksums, and SQLite integrity.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import platform
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

NAMESPACE = "pocket-id"
DEPLOYMENT = "pocket-id"
PVC_NAME = "pocket-id-data"
BITWARDEN_SECRET_NAME = "pocket-id"
K8S_SECRET_NAME = "pocket-id"
ARGOCD_NAMESPACE = "argocd"
ARGOCD_ROOT_APP = "infrastructure"
ARGOCD_POCKET_APP = "pocket-id"
ARGOCD_OIDC_SECRET_NAME = "argocd-pocket-id"
DEFAULT_HELPER_IMAGE = "busybox:1.37.0"
DEFAULT_REQUEST_TIMEOUT = "30s"
DEFAULT_ROLLOUT_TIMEOUT = "300s"
FORMAT_VERSION = 1
SQLITE_HEADER = b"SQLite format 3\x00"


class BackupError(RuntimeError):
    """Raised when a backup step fails safely."""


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


def is_inside_git_repo(path: Path) -> bool:
    current = path.resolve()
    if not current.is_dir():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return True
    return False


def resolve_output_path(raw_output: str | None, timestamp: str) -> Path:
    default_name = f"pocket-id-backup-{timestamp}.tar.gz.age"
    if raw_output:
        target = Path(raw_output).expanduser()
        if target.exists() and target.is_dir():
            target = target / default_name
        elif raw_output.endswith(("/", "\\")):
            target = target / default_name
    else:
        target = Path.home() / "pocket-id-backups" / default_name

    resolved = target.resolve()
    if is_inside_git_repo(resolved):
        raise BackupError(
            f"Refusing to write backup inside a Git repository: {resolved}\n"
            "Choose a path outside the repository (default: ~/pocket-id-backups/)."
        )
    if resolved.exists():
        raise BackupError(f"Output file already exists: {resolved}")
    return resolved


def require_tools(*tools: str) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise BackupError(f"Required command(s) not found on PATH: {', '.join(missing)}")


def resolve_kubeconfig(explicit: str | None, repo_root: Path) -> Path:
    raw = explicit or os.environ.get("KUBECONFIG") or os.environ.get("KUBECONFIG_PATH")
    path = Path(raw).expanduser() if raw else Path.home() / ".kube" / "kurza-infrastructure.yaml"
    if path.is_file() and path.stat().st_size > 0:
        return path

    if explicit or os.environ.get("KUBECONFIG"):
        raise BackupError(f"Kubeconfig does not exist or is empty: {path}")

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
        raise BackupError(f"Failed to retrieve kubeconfig at {path}")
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
            raise BackupError(f"kubectl {' '.join(args)} failed (exit {result.returncode}): {stderr}")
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


def wait_for_zero_pocket_pods(k: Kubectl, timeout_seconds: int = 180) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        pods = k.json("-n", NAMESPACE, "get", "pods", "-l", f"app={DEPLOYMENT}")
        items = pods.get("items", []) if pods else []
        if not items:
            return
        time.sleep(2)
    raise BackupError("Timed out waiting for Pocket ID pods to terminate.")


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


@contextlib.contextmanager
def quiesce_pocket_id(k: Kubectl, rollout_timeout: str = DEFAULT_ROLLOUT_TIMEOUT):
    """Pause both Argo CD self-heal layers and scale Pocket ID to 0, always resuming."""
    root_exists, root_auto = get_argocd_automated_sync(k, ARGOCD_ROOT_APP)
    app_exists, app_auto = get_argocd_automated_sync(k, ARGOCD_POCKET_APP)
    deploy = k.json("-n", NAMESPACE, "get", "deployment", DEPLOYMENT)
    if not deploy:
        raise BackupError(f"Deployment {NAMESPACE}/{DEPLOYMENT} not found.")
    original_replicas = deploy.get("spec", {}).get("replicas", 1)
    target_replicas = original_replicas if isinstance(original_replicas, int) and original_replicas > 0 else 1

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

        print(f"Scaling {NAMESPACE}/deployment/{DEPLOYMENT} to 0 for a consistent snapshot...", flush=True)
        k.run("-n", NAMESPACE, "scale", f"deployment/{DEPLOYMENT}", "--replicas=0")
        scaled_down = True
        wait_for_zero_pocket_pods(k)
        print("Pocket ID stopped cleanly.", flush=True)

        yield
    finally:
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
                print("Pocket ID is back online and healthy.", flush=True)
            except Exception as exc:  # noqa: BLE001
                resume_errors.append(f"wait for rollout: {exc}")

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
                raise BackupError("Failed to cleanly resume service: " + "; ".join(resume_errors))


def helper_pod_manifest(pod_name: str, helper_image: str, read_only: bool) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": NAMESPACE,
            "labels": {
                "app.kubernetes.io/managed-by": "pocket-id-backup-script",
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
                            "readOnly": read_only,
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


def capture_data_volume(k: Kubectl, dest_tar_gz: Path, helper_image: str) -> None:
    pod_name = f"pocket-id-backup-{secrets.token_hex(4)}"
    manifest = helper_pod_manifest(pod_name, helper_image, read_only=True)
    tar_script = (
        "set -eu; cd /app/data; set --; "
        'for f in .[!.]* ..?* *; do '
        '  [ -e "$f" ] || [ -L "$f" ] || continue; '
        '  [ "$f" = "lost+found" ] && continue; '
        '  set -- "$@" "./$f"; '
        "done; "
        '[ "$#" -gt 0 ] || { echo "No files found in /app/data" >&2; exit 1; }; '
        'tar -czf - "$@"'
    )

    try:
        print(f"Starting temporary read-only backup pod {NAMESPACE}/{pod_name}...", flush=True)
        k.run("apply", "-f", "-", input_bytes=json.dumps(manifest).encode("utf-8"))
        k.run("-n", NAMESPACE, "wait", "--for=condition=Ready", f"pod/{pod_name}", "--timeout=120s")

        print("Streaming /app/data archive from PVC...", flush=True)
        with dest_tar_gz.open("wb") as out_file:
            proc = subprocess.run(
                [*k.base_cmd(), "-n", NAMESPACE, "exec", pod_name, "--", "sh", "-c", tar_script],
                stdout=out_file,
                stderr=subprocess.PIPE,
                check=False,
            )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise BackupError(f"Failed streaming /app/data archive: {err}")
        if dest_tar_gz.stat().st_size == 0:
            raise BackupError("Captured data archive is empty.")
        print(f"Captured /app/data ({dest_tar_gz.stat().st_size:,} bytes compressed).", flush=True)
    finally:
        print(f"Removing temporary backup pod {NAMESPACE}/{pod_name}...", flush=True)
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


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> int:
    dest_resolved = dest_dir.resolve()
    file_count = 0
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            member_path = (dest_resolved / member.name).resolve()
            if member_path != dest_resolved and dest_resolved not in member_path.parents:
                raise BackupError(f"Unsafe path in archive: {member.name}")
            if member.isdev() or member.isfifo():
                raise BackupError(f"Unsupported special file in archive: {member.name}")
            if member.issym() or member.islnk():
                link_base = member_path.parent if member.issym() else dest_resolved
                link_target = (link_base / member.linkname).resolve()
                if link_target != dest_resolved and dest_resolved not in link_target.parents:
                    raise BackupError(f"Unsafe link target in archive: {member.name} -> {member.linkname}")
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
                    raise BackupError(f"SQLite integrity_check failed for {rel_path}: {rows}")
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
            raise BackupError(f"SQLite inspection failed for {rel_path}: {exc}") from exc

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
        raise BackupError("No SQLite database found inside /app/data archive.")
    return databases


def read_k8s_secret_value(secret_obj: dict[str, Any], key: str) -> str:
    raw_b64 = secret_obj.get("data", {}).get(key)
    if not raw_b64:
        raise BackupError(
            f"Secret {secret_obj.get('metadata', {}).get('namespace')}/"
            f"{secret_obj.get('metadata', {}).get('name')} is missing key '{key}'."
        )
    return base64.b64decode(raw_b64).decode("utf-8")


def collect_cluster_metadata_and_secrets(k: Kubectl) -> tuple[dict[str, Any], dict[str, Any]]:
    server_proc = k.run("config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}")
    api_server = server_proc.stdout.decode("utf-8").strip()

    deploy = k.json("-n", NAMESPACE, "get", "deployment", DEPLOYMENT)
    if not deploy:
        raise BackupError(f"Deployment {NAMESPACE}/{DEPLOYMENT} not found.")
    containers = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    pocket_containers = [c for c in containers if c.get("name") == "pocket-id"]
    image = pocket_containers[0]["image"] if pocket_containers else containers[0]["image"]

    pvc = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
    if not pvc:
        raise BackupError(f"PVC {NAMESPACE}/{PVC_NAME} not found.")
    pvc_uid = pvc["metadata"]["uid"]

    bw_secret = k.json("-n", NAMESPACE, "get", "bitwardensecret", BITWARDEN_SECRET_NAME, allow_not_found=True)
    bw_refs: dict[str, str | None] = {
        "organization_id": None,
        "encryption_key_secret_id": None,
        "api_key_secret_id": None,
    }
    if bw_secret:
        spec = bw_secret.get("spec", {})
        bw_refs["organization_id"] = spec.get("organizationId")
        for mapping in spec.get("map", []):
            if mapping.get("secretKeyName") == "encryption-key":
                bw_refs["encryption_key_secret_id"] = mapping.get("bwSecretId")
            elif mapping.get("secretKeyName") == "api-key":
                bw_refs["api_key_secret_id"] = mapping.get("bwSecretId")

    pocket_secret = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME)
    if not pocket_secret:
        raise BackupError(f"Secret {NAMESPACE}/{K8S_SECRET_NAME} not found.")
    encryption_key = read_k8s_secret_value(pocket_secret, "encryption-key")

    oidc_secret_obj = k.json(
        "-n",
        ARGOCD_NAMESPACE,
        "get",
        "secret",
        ARGOCD_OIDC_SECRET_NAME,
        allow_not_found=True,
    )
    argocd_oidc_client_secret: str | None = None
    if oidc_secret_obj and oidc_secret_obj.get("data", {}).get("client-secret"):
        argocd_oidc_client_secret = read_k8s_secret_value(oidc_secret_obj, "client-secret")

    metadata = {
        "cluster_api_server": api_server,
        "pocket_id_image": image,
        "namespace": NAMESPACE,
        "pvc_name": PVC_NAME,
        "pvc_uid": pvc_uid,
        "bitwarden_refs": bw_refs,
    }
    secret_payload = {
        "encryption_key": encryption_key,
        "argocd_oidc_client_secret": argocd_oidc_client_secret,
    }
    return metadata, secret_payload


def create_bundle_archive(bundle_path: Path, data_tar_gz: Path, manifest_path: Path, secrets_path: Path) -> None:
    with tarfile.open(bundle_path, "w:gz") as tar:
        tar.add(manifest_path, arcname="manifest.json")
        tar.add(data_tar_gz, arcname="data.tar.gz")
        tar.add(secrets_path, arcname="secrets.json")


def set_restrictive_permissions(path: Path, is_dir: bool = False) -> None:
    if platform.system() != "Windows":
        os.chmod(path, 0o700 if is_dir else 0o600)


def encrypt_with_age(bundle_path: Path, encrypted_path: Path) -> None:
    banner(
        "STEP 1/2: ENCRYPT BACKUP",
        "Enter a strong passphrase and confirm it below.",
        "IMPORTANT: Do NOT leave it blank (age auto-generates a passphrase if blank).",
    )
    proc = subprocess.run(
        ["age", "-p", "-o", str(encrypted_path), str(bundle_path)],
        check=False,
    )
    if proc.returncode != 0 or not encrypted_path.is_file() or encrypted_path.stat().st_size == 0:
        raise BackupError("age encryption failed or was cancelled.")


def verify_encrypted_backup(
    encrypted_path: Path,
    expected_manifest: dict[str, Any],
    work_dir: Path,
    max_attempts: int = 3,
) -> None:
    banner(
        "STEP 2/2: VERIFY BACKUP DECRYPTION & INTEGRITY",
        "Re-enter the SAME passphrase below to prove the archive is decryptable",
        "and that every checksum and SQLite integrity check passes.",
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    decrypted_bundle = work_dir / "verify-bundle.tar.gz"
    for attempt in range(1, max_attempts + 1):
        if decrypted_bundle.exists():
            decrypted_bundle.unlink()
        proc = subprocess.run(
            ["age", "-d", "-o", str(decrypted_bundle), str(encrypted_path)],
            check=False,
        )
        if proc.returncode == 0 and decrypted_bundle.is_file() and decrypted_bundle.stat().st_size > 0:
            break
        remaining = max_attempts - attempt
        if remaining > 0:
            print(f"Decryption failed. Please try again ({remaining} attempt(s) left).\n", flush=True)
        else:
            raise BackupError(
                f"Could not decrypt newly created backup {encrypted_path}. "
                "Verify your passphrase or re-run the backup."
            )

    verify_dir = work_dir / "verify-extract"
    verify_dir.mkdir(parents=True, exist_ok=True)
    safe_extract_tar(decrypted_bundle, verify_dir)

    manifest_file = verify_dir / "manifest.json"
    data_file = verify_dir / "data.tar.gz"
    secrets_file = verify_dir / "secrets.json"
    for required in (manifest_file, data_file, secrets_file):
        if not required.is_file():
            raise BackupError(f"Verified bundle is missing {required.name}")

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest != expected_manifest:
        raise BackupError("Decrypted manifest.json does not match original manifest.")

    fingerprints = manifest["fingerprints"]
    if sha256_file(data_file) != fingerprints["data_tar_gz_sha256"]:
        raise BackupError("Decrypted data.tar.gz SHA-256 mismatch.")
    if sha256_file(secrets_file) != fingerprints["secrets_json_sha256"]:
        raise BackupError("Decrypted secrets.json SHA-256 mismatch.")

    secret_data = json.loads(secrets_file.read_text(encoding="utf-8"))
    if sha256_bytes(secret_data["encryption_key"].encode("utf-8")) != fingerprints["encryption_key_sha256"]:
        raise BackupError("Decrypted encryption_key SHA-256 mismatch.")

    data_extract = verify_dir / "data"
    data_extract.mkdir(parents=True, exist_ok=True)
    safe_extract_tar(data_file, data_extract)
    verified_dbs = inspect_sqlite_databases(data_extract)
    if verified_dbs != manifest["sqlite_databases"]:
        raise BackupError("Decrypted SQLite database metadata/checksums do not match manifest.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Take and verify an age-encrypted off-cluster backup of Pocket ID.",
    )
    parser.add_argument(
        "--output",
        help="Output .tar.gz.age file or directory (default: ~/pocket-id-backups/). Must be outside Git.",
    )
    parser.add_argument("--kubeconfig", help="Path to cluster kubeconfig.")
    parser.add_argument(
        "--helper-image",
        default=DEFAULT_HELPER_IMAGE,
        help=f"Temporary pod image used to read /app/data (default: {DEFAULT_HELPER_IMAGE}).",
    )
    parser.add_argument("--request-timeout", default=DEFAULT_REQUEST_TIMEOUT)
    parser.add_argument("--rollout-timeout", default=DEFAULT_ROLLOUT_TIMEOUT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    now = dt.datetime.now(dt.timezone.utc)
    timestamp_slug = now.strftime("%Y%m%dT%H%M%SZ")
    created_at_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    require_tools("kubectl", "age")
    output_path = resolve_output_path(args.output, timestamp_slug)
    kubeconfig = resolve_kubeconfig(args.kubeconfig, repo_root)
    k = Kubectl(kubeconfig, request_timeout=args.request_timeout)

    print(f"Using kubeconfig: {kubeconfig}", flush=True)
    print(f"Target backup file: {output_path}", flush=True)

    metadata, secret_payload = collect_cluster_metadata_and_secrets(k)

    work_dir = Path(tempfile.mkdtemp(prefix="pocket-id-backup-"))
    set_restrictive_permissions(work_dir, is_dir=True)
    try:
        data_tar_gz = work_dir / "data.tar.gz"
        with quiesce_pocket_id(k, rollout_timeout=args.rollout_timeout):
            capture_data_volume(k, data_tar_gz, helper_image=args.helper_image)

        inspect_dir = work_dir / "inspect"
        inspect_dir.mkdir(parents=True, exist_ok=True)
        data_file_count = safe_extract_tar(data_tar_gz, inspect_dir)
        sqlite_dbs = inspect_sqlite_databases(inspect_dir)

        total_users = sum(db.get("user_count", 0) for db in sqlite_dbs if "user_count" in db)
        if total_users == 0:
            print(
                "WARNING: Pocket ID database reports 0 users. Confirm this is expected.",
                file=sys.stderr,
                flush=True,
            )

        secrets_path = work_dir / "secrets.json"
        secrets_bytes = (json.dumps(secret_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        secrets_path.write_bytes(secrets_bytes)
        set_restrictive_permissions(secrets_path)

        oidc_secret = secret_payload.get("argocd_oidc_client_secret")
        manifest: dict[str, Any] = {
            "format_version": FORMAT_VERSION,
            "created_at_utc": created_at_utc,
            **metadata,
            "data_files_count": data_file_count,
            "sqlite_databases": sqlite_dbs,
            "fingerprints": {
                "data_tar_gz_sha256": sha256_file(data_tar_gz),
                "secrets_json_sha256": sha256_file(secrets_path),
                "encryption_key_sha256": sha256_bytes(secret_payload["encryption_key"].encode("utf-8")),
                "argocd_oidc_client_secret_sha256": (
                    sha256_bytes(oidc_secret.encode("utf-8")) if oidc_secret else None
                ),
            },
        }
        manifest_path = work_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        bundle_path = work_dir / "bundle.tar.gz"
        create_bundle_archive(bundle_path, data_tar_gz, manifest_path, secrets_path)
        set_restrictive_permissions(bundle_path)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        set_restrictive_permissions(output_path.parent, is_dir=True)
        tmp_encrypted = output_path.parent / f".{output_path.name}.{secrets.token_hex(4)}.tmp"
        try:
            encrypt_with_age(bundle_path, tmp_encrypted)
            set_restrictive_permissions(tmp_encrypted)
            os.replace(tmp_encrypted, output_path)
        except Exception:
            if tmp_encrypted.exists():
                tmp_encrypted.unlink()
            raise

        verify_encrypted_backup(output_path, manifest, work_dir)
        archive_sha256 = sha256_file(output_path)

        banner(
            "BACKUP COMPLETE & VERIFIED",
            f"Archive:          {output_path}",
            f"Archive SHA-256:  {archive_sha256}",
            f"Timestamp (UTC):  {created_at_utc}",
            f"Pocket ID image:  {manifest['pocket_id_image']}",
            f"PVC UID:          {manifest['pvc_uid']}",
            f"Files captured:   {data_file_count}",
            f"SQLite DBs:       {len(sqlite_dbs)} (all PRAGMA integrity_check = ok, users = {total_users})",
            f"Encryption key:   sha256:{manifest['fingerprints']['encryption_key_sha256'][:16]}... (included encrypted)",
            f"Argo CD OIDC key: {'included encrypted' if oidc_secret else 'not present in cluster'}",
            "",
            "Keep this archive and its passphrase outside GitHub.",
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BackupError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nAborted by user.", file=sys.stderr)
        raise SystemExit(130)
