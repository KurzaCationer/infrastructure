#!/usr/bin/env python3
"""Restore an age-encrypted Pocket ID backup to the cluster.

Decrypts and verifies the archive before mutating the cluster, ensures Cloudflare
enrollment restriction is active during restore, reconciles the AWS SSM
encryption key on fresh rebuilds (via aws ssm put-parameter), restores /app/data with Argo CD
self-heal safely paused/resumed, reconciles empty terraform/layers/03-identity state on
fresh rebuilds, and lets the operator choose public access from the terminal.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pocket import APPROVAL_ANNOTATION as APPROVAL_ANNOTATION
from pocket import (
    DEFAULT_HELPER_IMAGE,
    DEFAULT_REPOSITORY,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_ROLLOUT_TIMEOUT,
    DEPLOYMENT,
    EXTERNAL_SECRET_NAME,
    FORMAT_VERSION,
    K8S_SECRET_NAME,
    NAMESPACE,
    PVC_NAME,
    Kubectl,
    approval_annotation,
    approved,
    banner,
    check_identity_state,
    dispatch_and_watch_enrollment,
    helper_pod_manifest,
    inspect_sqlite_databases,
    load_local_profile,
    maintenance,
    quiesce_pocket_id,
    require_tools,
    resolve_kubeconfig,
    safe_extract_tar,
    set_restrictive_permissions,
    sha256_bytes,
    sha256_file,
    state_managed_map,
    tf_data_dir,
)
from pocket import MaintenanceError as RestoreError

SERVICE = "pocket-id"
SERVICE_PORT = 1411


def decrypt_and_validate_backup(
    backup_path: Path,
    work_dir: Path,
    allow_empty_db: bool = False,
    max_attempts: int = 3,
    identity_file: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path, list[dict[str, Any]]]:
    if not backup_path.is_file():
        raise RestoreError(f"Backup archive not found: {backup_path}")
    if identity_file is not None and not identity_file.is_file():
        raise RestoreError(f"age identity file not found: {identity_file}")

    banner(
        "STEP 1: DECRYPT & VERIFY BACKUP ARCHIVE",
        f"Archive: {backup_path}",
        f"Using age identity file: {identity_file}" if identity_file else "Enter the backup passphrase below.",
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    decrypted_bundle = work_dir / "bundle.tar.gz"
    attempts = 1 if identity_file else max_attempts
    cmd_base = ["age", "-d", *(["-i", str(identity_file)] if identity_file else [])]
    for attempt in range(1, attempts + 1):
        if decrypted_bundle.exists():
            decrypted_bundle.unlink()
        proc = subprocess.run(
            [*cmd_base, "-o", str(decrypted_bundle), str(backup_path)],
            check=False,
        )
        if proc.returncode == 0 and decrypted_bundle.is_file() and decrypted_bundle.stat().st_size > 0:
            break
        remaining = attempts - attempt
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

    ext_secret = k.json("-n", NAMESPACE, "get", "externalsecret", EXTERNAL_SECRET_NAME, allow_not_found=True)
    encryption_param: str | None = None
    if ext_secret:
        for mapping in ext_secret.get("spec", {}).get("data", []):
            if mapping.get("secretKey") == "encryption-key":
                encryption_param = (mapping.get("remoteRef") or {}).get("key")
                break

    k8s_secret = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME, allow_not_found=True)
    current_key = read_k8s_secret_value(k8s_secret, "encryption-key") if k8s_secret else None

    return {
        "api_server": api_server,
        "image": image,
        "pvc": pvc,
        "pvc_uid": pvc["metadata"]["uid"],
        "encryption_param": encryption_param,
        "current_encryption_key_sha256": sha256_bytes(current_key.encode("utf-8")) if current_key else None,
    }


def gh_variable_get(repo: str, name: str, required: bool = True, *, profile: str = "production") -> str | None:
    if name in os.environ and os.environ[name].strip():
        return os.environ[name].strip()
    profile_data = load_local_profile(profile)
    profile_map = {
        "TF_STATE_BUCKET": profile_data.get("tfStateBucket"),
        "AWS_REGION": profile_data.get("awsRegion"),
        "TS_MAGICDNS_DOMAIN": profile_data.get("tailscaleMagicDnsDomain"),
        "BACKUP_BUCKET": profile_data.get("backupBucket"),
        "POCKET_BACKUP_AGE_RECIPIENT": profile_data.get("pocketBackupAgeRecipient"),
    }
    if profile_map.get(name):
        return str(profile_map[name])
    if shutil.which("gh") is None:
        if required:
            raise RestoreError(
                f"Required command 'gh' not found on PATH (or set {name} in environment)."
            )
        return None
    env_name = profile_data.get("environment")
    env_flags = ["--env", str(env_name)] if env_name else []
    proc = subprocess.run(
        ["gh", "variable", "get", name, "--repo", repo, *env_flags, "--json", "value", "--jq", ".value"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    if required:
        raise RestoreError(
            f"Could not read GitHub environment '{env_name}' variable '{name}' (or set {name} in environment)."
        )
    return None


def _profile_tf_env(profile: str, layer: str) -> dict[str, str]:
    env = dict(os.environ)
    data_dir = tf_data_dir(profile, layer)
    if data_dir is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
        env["TF_DATA_DIR"] = str(data_dir)
    return env


def _resolve_target_revision(repo_root: Path, state_map: dict[tuple[str, str], dict[str, Any]] | None = None) -> str:
    if state_map:
        rel = state_map.get(("helm_release", "argocd_root"))
        if rel:
            for raw_values in rel.get("values") or []:
                try:
                    import yaml  # noqa: PLC0415
                    rev = yaml.safe_load(raw_values)["applications"]["infrastructure"]["source"]["targetRevision"]
                    if isinstance(rev, str) and len(rev) == 40:
                        return rev
                except Exception:  # noqa: BLE001
                    pass
    proc = subprocess.run(["git", "-C", str(repo_root), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    sha = proc.stdout.strip()
    if proc.returncode == 0 and len(sha) == 40:
        return sha
    raise RestoreError("Could not resolve a 40-character target_revision SHA for recovery-test bootstrap state refresh.")


def refresh_bootstrap_encryption_key_state(
    repo_root: Path,
    repo: str,
    backup_encryption_key: str,
    *,
    profile: str = "production",
) -> None:
    require_tools("terraform")
    if profile == "production":
        state_bucket = gh_variable_get(repo, "TF_STATE_BUCKET", required=True)
        aws_region = gh_variable_get(repo, "AWS_REGION", required=True)
        ts_domain = gh_variable_get(repo, "TS_MAGICDNS_DOMAIN", required=True)
    else:
        state_bucket = gh_variable_get(repo, "TF_STATE_BUCKET", required=True, profile=profile)
        aws_region = gh_variable_get(repo, "AWS_REGION", required=True, profile=profile)
        ts_domain = gh_variable_get(repo, "TS_MAGICDNS_DOMAIN", required=True, profile=profile)
    assert state_bucket and aws_region and ts_domain

    bootstrap_dir = repo_root / "terraform" / "layers" / "02-bootstrap"
    base_env = _profile_tf_env(profile, "bootstrap")
    print("Refreshing terraform/layers/02-bootstrap encryption key state...", flush=True)
    init_proc = subprocess.run(
        [
            "terraform",
            f"-chdir={bootstrap_dir}",
            "init",
            "-reconfigure",
            "-input=false",
            "-lockfile=readonly",
            f"-backend-config=bucket={state_bucket}",
            f"-backend-config=region={aws_region}",
        ],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        err = init_proc.stderr.strip().replace(backup_encryption_key, "[redacted]")
        raise RestoreError(f"terraform/layers/02-bootstrap init failed: {err}")

    env = {
        **base_env,
        "TF_VAR_profile": profile,
        "TF_VAR_state_bucket": state_bucket,
        "TF_VAR_aws_region": aws_region,
        "TF_VAR_tailscale_magicdns_domain": ts_domain,
        # eso_aws_* variables are ephemeral/write-only (data_wo);
        # -refresh-only never writes them, so satisfy validation if unset.
        "TF_VAR_eso_aws_access_key_id": os.environ.get("TF_VAR_eso_aws_access_key_id") or "unused-for-refresh",
        "TF_VAR_eso_aws_secret_access_key": os.environ.get("TF_VAR_eso_aws_secret_access_key") or "unused-for-refresh",
        "TF_LOG": "OFF",
        "TF_LOG_PROVIDER": "OFF",
        "CHECKPOINT_DISABLE": "1",
    }
    if profile == "recovery-test":
        existing_bootstrap = read_state("bootstrap", profile=profile)
        env["TF_VAR_allow_recovery_test_apply"] = "true"
        env["TF_VAR_target_revision"] = _resolve_target_revision(repo_root, existing_bootstrap)
    refresh_proc = subprocess.run(
        [
            "terraform",
            f"-chdir={bootstrap_dir}",
            "apply",
            "-refresh-only",
            "-target=aws_ssm_parameter.pocket_id_encryption",
            "-input=false",
            "-no-color",
            "-auto-approve",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if refresh_proc.returncode != 0:
        err = refresh_proc.stderr.strip().replace(backup_encryption_key, "[redacted]")
        raise RestoreError(f"terraform/layers/02-bootstrap refresh failed: {err}")

    bootstrap_state = read_state("bootstrap") if profile == "production" else read_state("bootstrap", profile=profile)
    key_record = bootstrap_state.get(("aws_ssm_parameter", "pocket_id_encryption"))
    if not key_record or key_record.get("value") != backup_encryption_key:
        raise RestoreError(
            "Bootstrap state pocket_id_encryption.value does not match the restored backup key after refresh."
        )
    print("Verified terraform/layers/02-bootstrap state matches restored encryption key.", flush=True)


def reconcile_encryption_key(
    k: Kubectl,
    repo: str,
    cluster_state: dict[str, Any],
    backup_encryption_key: str,
    backup_key_sha256: str,
    work_dir: Path,
    repo_root: Path | None = None,
    *,
    profile: str = "production",
) -> None:
    if cluster_state["current_encryption_key_sha256"] == backup_key_sha256:
        print("Cluster encryption-key already matches backup.", flush=True)
        return

    param_name = cluster_state.get("encryption_param")
    if not param_name or not param_name.startswith("/"):
        raise RestoreError(
            "Cluster encryption-key does not match backup, and ExternalSecret/pocket-id "
            "does not contain a resolved SSM encryption-key parameter name."
        )
    key_bytes = len(backup_encryption_key.encode("utf-8"))
    if key_bytes < 1 or key_bytes > 4096:
        raise RestoreError(f"Backup encryption key byte length {key_bytes} exceeds SSM Standard tier limit.")

    aws_region = (
        gh_variable_get(repo, "AWS_REGION", required=True)
        if profile == "production"
        else gh_variable_get(repo, "AWS_REGION", required=True, profile=profile)
    )
    assert aws_region

    banner(
        "ENCRYPTION KEY MISMATCH DETECTED (FRESH REBUILD)",
        f"Updating SSM parameter {param_name} to match the backed-up key",
        "and waiting for External Secrets Operator to resync Secret/pocket-id before restoring data.",
    )
    require_tools("aws")
    payload_path = work_dir / "put-encryption-key.json"
    payload_path.write_text(
        json.dumps({
            "Name": param_name,
            "Value": backup_encryption_key,
            "Type": "SecureString",
            "Tier": "Standard",
            "Overwrite": True,
        }),
        encoding="utf-8",
    )
    set_restrictive_permissions(payload_path)
    try:
        put_proc = subprocess.run(
            ["aws", "ssm", "put-parameter", "--region", aws_region, "--cli-input-json", f"file://{payload_path}"],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        if payload_path.exists():
            payload_path.unlink()
    if put_proc.returncode != 0:
        err = put_proc.stderr.strip().replace(backup_encryption_key, "[redacted]")
        raise RestoreError(f"aws ssm put-parameter failed for {param_name} (exit {put_proc.returncode}): {err}")
    print(f"Updated SSM parameter {param_name}. Triggering Kubernetes Secret resync...", flush=True)

    now_epoch = str(int(time.time()))
    k.run(
        "-n",
        NAMESPACE,
        "annotate",
        "externalsecret",
        EXTERNAL_SECRET_NAME,
        f"force-sync={now_epoch}",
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
                if profile == "production":
                    refresh_bootstrap_encryption_key_state(
                        repo_root or Path(__file__).resolve().parents[1],
                        repo,
                        backup_encryption_key,
                    )
                else:
                    refresh_bootstrap_encryption_key_state(
                        repo_root or Path(__file__).resolve().parents[1],
                        repo,
                        backup_encryption_key,
                        profile=profile,
                    )
                return
        time.sleep(3)

    raise RestoreError(
        "Timed out waiting for External Secrets Operator to resync Secret/pocket-id with the updated encryption-key. "
        "Aborting before touching /app/data."
    )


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
    manifest = helper_pod_manifest(pod_name, helper_image, read_only=False)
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
                capture_output=True,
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


def import_admin_group(
    identity_dir: Path,
    base_url: str,
    api_key: str,
    group_id: str,
    *,
    tf_env: dict[str, str] | None = None,
) -> None:
    # Use the initialized identity backend and lock file, but configure just
    # the Pocket ID provider through the private port-forward during import.
    config = """
terraform {
  required_providers {
    pocketid = { source = "pocket-id/pocketid" }
  }
}
provider "pocketid" {}
resource "pocketid_group" "argocd_admins" {
  name          = "argocd-admins"
  friendly_name = "Argo CD administrators"
}
"""
    env = {
        **(tf_env if tf_env is not None else os.environ),
        "POCKETID_BASE_URL": base_url,
        "POCKETID_API_TOKEN": api_key,
        "TF_LOG": "OFF",
        "TF_LOG_PROVIDER": "OFF",
    }
    with tempfile.TemporaryDirectory(prefix="pocket-id-import-") as tmp:
        (Path(tmp) / "main.tf").write_text(config, encoding="utf-8")
        result = subprocess.run(
            ["terraform", f"-chdir={identity_dir}", "import", "-input=false", "-no-color",
             f"-config={tmp}", "pocketid_group.argocd_admins", group_id],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode:
        error = result.stderr.strip().replace(api_key, "[redacted]")
        raise RestoreError(f"Terraform group import failed. Argo CD client unchanged.\n{error}")
    print("Imported pocketid_group.argocd_admins successfully.", flush=True)


def identity_resources(identity_dir: Path, *, tf_env: dict[str, str] | None = None) -> set[str]:
    result = subprocess.run(
        ["terraform", f"-chdir={identity_dir}", "state", "list"],
        env=tf_env,
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RestoreError(f"terraform/layers/03-identity state list failed: {result.stderr.strip()}")
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def verify_tracked_identity(
    k: Kubectl,
    api_key: str,
    sqlite_dbs: list[dict[str, Any]],
    *,
    secret_payload: dict[str, Any] | None = None,
    resume_mode: bool = False,
    profile: str = "production",
) -> None:
    identity = read_state("identity") if profile == "production" else read_state("identity", profile=profile)
    group = identity.get(("pocketid_group", "argocd_admins"))
    tracked_group_id = group.get("id") if isinstance(group, dict) else None
    if not tracked_group_id:
        raise RestoreError("Tracked argocd_admins group is missing an ID in 03-identity state.")

    if not resume_mode and any(db.get("argocd_admins_group_id") not in (None, tracked_group_id) for db in sqlite_dbs):
        raise RestoreError("Tracked argocd-admins group ID does not match the restored archive.")

    client = identity.get(("pocketid_client", "argocd"))
    ssm_client = identity.get(("aws_ssm_parameter", "argocd_client"))
    k8s_oidc = identity.get(("kubernetes_secret_v1", "argocd_oidc"))
    client_secret = client.get("client_secret") if isinstance(client, dict) else None
    ssm_secret = ssm_client.get("value") if isinstance(ssm_client, dict) else None
    k8s_secret = (k8s_oidc.get("data") or {}).get("client-secret") if isinstance(k8s_oidc, dict) else None

    if (
        not isinstance(client, dict)
        or client.get("client_id") != "argocd"
        or not client_secret
        or client_secret != ssm_secret
        or client_secret != k8s_secret
    ):
        raise RestoreError(
            "Tracked argocd client secret does not match between Pocket ID, SSM, and Kubernetes in 03-identity state."
        )

    if not resume_mode:
        archive_oidc = (secret_payload or {}).get("argocd_oidc_client_secret")
        if not archive_oidc:
            raise RestoreError(
                "Backup archive is missing argocd_oidc_client_secret; cannot verify tracked argocd client."
            )
        if archive_oidc != client_secret:
            raise RestoreError(
                "Tracked argocd client secret in 03-identity state does not match the restored backup archive."
            )

    client_path = "/api/admin/clients/argocd"
    with port_forward_pocket_id(k) as local_base:
        groups = pocket_api_request(local_base, api_key, "GET", "/api/admin/user-groups?search=argocd-admins")
        items = groups.get("data") if isinstance(groups, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise RestoreError("Unexpected Pocket ID group response while verifying tracked identity.")
        matches = [g.get("id") for g in items if g.get("name") == "argocd-admins"]
        if len(matches) != 1 or matches[0] != tracked_group_id:
            raise RestoreError("Tracked argocd-admins group ID does not match live Pocket ID.")

        live_client = pocket_api_request(local_base, api_key, "GET", client_path, allow_missing=True)
        if (
            not isinstance(live_client, dict)
            or live_client.get("id") != "argocd"
            or live_client.get("name") != "Argo CD"
        ):
            raise RestoreError("Tracked argocd client is missing or mismatched in live Pocket ID.")

    if resume_mode:
        print(
            "Verified tracked argocd-admins group and argocd client match live Pocket ID and 03-identity state "
            "(archive comparison skipped in --resume-identity mode).",
            flush=True,
        )
    else:
        print(
            "Verified tracked argocd-admins group and argocd client match the restored archive, "
            "03-identity state, and live Pocket ID.",
            flush=True,
        )


def reconcile_identity_for_fresh_rebuild(
    k: Kubectl,
    repo_root: Path,
    repo: str,
    sqlite_dbs: list[dict[str, Any]],
    *,
    secret_payload: dict[str, Any] | None = None,
    resume_mode: bool = False,
    profile: str = "production",
    assume_yes: bool = False,
) -> None:
    require_tools("terraform", "gh")
    if profile == "production":
        state_bucket = gh_variable_get(repo, "TF_STATE_BUCKET", required=True)
        aws_region = gh_variable_get(repo, "AWS_REGION", required=True)
    else:
        state_bucket = gh_variable_get(repo, "TF_STATE_BUCKET", required=True, profile=profile)
        aws_region = gh_variable_get(repo, "AWS_REGION", required=True, profile=profile)
    assert state_bucket and aws_region

    identity_dir = repo_root / "terraform" / "layers" / "03-identity"
    tf_env = _profile_tf_env(profile, "identity")
    print("Checking terraform/layers/03-identity remote state...", flush=True)
    init_proc = subprocess.run(
        [
            "terraform",
            f"-chdir={identity_dir}",
            "init",
            "-reconfigure",
            "-input=false",
            "-lockfile=readonly",
            f"-backend-config=bucket={state_bucket}",
            f"-backend-config=region={aws_region}",
        ],
        env=tf_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RestoreError(f"terraform/layers/03-identity init failed: {init_proc.stderr.strip()}")

    tracked = identity_resources(identity_dir, tf_env=tf_env)
    has_group = "pocketid_group.argocd_admins" in tracked
    has_client = "pocketid_client.argocd" in tracked

    k8s_secret = k.json("-n", NAMESPACE, "get", "secret", K8S_SECRET_NAME)
    api_key = read_k8s_secret_value(k8s_secret, "api-key") if k8s_secret else None
    if not api_key:
        raise RestoreError(f"Secret {NAMESPACE}/{K8S_SECRET_NAME} is missing api-key.")

    if has_group and has_client:
        if profile == "production":
            verify_tracked_identity(
                k,
                api_key,
                sqlite_dbs,
                secret_payload=secret_payload,
                resume_mode=resume_mode,
            )
        else:
            verify_tracked_identity(
                k,
                api_key,
                sqlite_dbs,
                secret_payload=secret_payload,
                resume_mode=resume_mode,
                profile=profile,
            )
        return

    banner("RECONCILING FRESH-REBUILD TERRAFORM IDENTITY STATE")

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
            import_admin_group(identity_dir, local_base, api_key, group_id, tf_env=tf_env)

        if not has_client:
            client = pocket_api_request(local_base, api_key, "GET", client_path, allow_missing=True)
            if client is None:
                print("No restored argocd client found. Terraform can create it at release.", flush=True)
                return
            if not isinstance(client, dict) or client.get("id") != "argocd" or client.get("name") != "Argo CD":
                raise RestoreError("Unexpected Pocket ID client. Refusing to remove it.")
            print("The restored argocd client is absent from Terraform state. Removing it interrupts SSO "
                  "until release recreates it with a new secret.", flush=True)
            if assume_yes:
                print("Auto-confirmed client replacement (--yes).", flush=True)
            elif input("Type 'replace' to remove this client now: ").strip() != "replace":
                raise RestoreError("Client unchanged. Resume later with --resume-identity.")
            # The operator may have paused while another apply picked up the client.
            current = identity_resources(identity_dir, tf_env=tf_env)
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


def read_state(layer: str, *, profile: str = "production", init_backend: bool = False) -> dict:
    layer_dirs = {
        "cluster": "01-cluster",
        "bootstrap": "02-bootstrap",
        "identity": "03-identity",
    }
    root = Path(__file__).resolve().parents[1]
    env = {**_profile_tf_env(profile, layer), "TF_LOG": "OFF", "CHECKPOINT_DISABLE": "1"}
    layer_dir = root / "terraform" / "layers" / layer_dirs[layer]
    if init_backend:
        profile_data = load_local_profile(profile)
        init = subprocess.run(
            [
                "terraform", f"-chdir={layer_dir}", "init", "-reconfigure",
                "-input=false", "-lockfile=readonly",
                f"-backend-config=bucket={profile_data['tfStateBucket']}",
                f"-backend-config=region={profile_data['awsRegion']}",
            ],
            capture_output=True, timeout=60, check=False, env=env,
        )
        check(init.returncode == 0, layer + " backend initialized")
    result = subprocess.run(
        ["terraform", f"-chdir={layer_dir}", "state", "pull"],
        capture_output=True, timeout=60, check=False, env=env,
    )
    check(result.returncode == 0 and bool(result.stdout.strip()), layer + " state readable")
    return state_managed_map(result.stdout)


def compare_identity(manifest: dict, payload: dict, dbs: list[dict], *, profile: str = "production") -> None:
    if profile == "production":
        bootstrap = read_state("bootstrap")
        identity = read_state("identity")
    else:
        bootstrap = read_state("bootstrap", profile=profile, init_backend=True)
        identity = read_state("identity", profile=profile, init_backend=True)
    for label in check_identity_state(manifest, payload, dbs, bootstrap, identity):
        print("PASS - " + label, flush=True)


def verify_only(archive: Path, identity_file: Path | None = None, *, profile: str = "production") -> None:
    require_tools("age", "terraform")
    if not archive.is_file() or any((parent / ".git").exists() for parent in archive.parents):
        raise RestoreError("Choose an existing encrypted archive outside Git.")
    digest = sha256_file(archive)
    with tempfile.TemporaryDirectory(prefix="pocket-id-drill-") as tmp:
        folder = Path(tmp)
        manifest, payload, _, dbs = decrypt_and_validate_backup(archive, folder, identity_file=identity_file)
        try:
            if profile == "production":
                compare_identity(manifest, payload, dbs)
            else:
                compare_identity(manifest, payload, dbs, profile=profile)
        except (KeyError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            raise RestoreError("Could not verify the expected bootstrap and identity state records.") from exc
    check(not folder.exists() and digest == sha256_file(archive),
          "Temporary data removed and encrypted archive unchanged")
    now = dt.datetime.now(dt.UTC)
    receipt = archive.with_name(archive.name + "." + now.strftime("%Y%m%dT%H%M%SZ") + ".verified.json")
    with os.fdopen(os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
        json.dump({"archive": archive.name, "sha256": digest, "created_utc": manifest["created_at_utc"],
                   "verified_utc": now.isoformat(), "image": manifest["pocket_id_image"],
                   "verified": ["local extraction", "SQLite", "bootstrap key and reference",
                                "identity state admin group", "OIDC secret"]}, f, indent=2)
    print("LOCAL RESTORE VERIFIED - private receipt saved beside archive")


def check_claim(pvc: dict[str, Any] | None, expected_uid: str) -> dict[str, Any]:
    if not pvc:
        raise RestoreError("Pocket ID claim missing, replaced or being deleted. Stopping.")
    meta = pvc.get("metadata", {})
    if not expected_uid or meta.get("uid") != expected_uid or meta.get("deletionTimestamp"):
        raise RestoreError("Pocket ID claim missing, replaced or being deleted. Stopping.")
    if pvc.get("status", {}).get("phase") != "Bound":
        raise RestoreError("Pocket ID claim must be bound.")
    return pvc


def restrict_access(k: Kubectl, repo: str, uid: str, owner: str = "", *, profile: str = "production", ref: str = "main") -> None:
    # The workflow verifies the Cloudflare rule and tests both URLs from the runner.
    dispatch_and_watch_enrollment(repo, action="restrict", claim_uid=uid, maintenance_run=owner, profile=profile, ref=ref)
    claim = check_claim(k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME), uid)
    if (claim["metadata"].get("annotations") or {}).get(approval_annotation(profile)):
        raise RestoreError("PVC approval still present after restrict workflow.")


def publish(k: Kubectl, repo: str, uid: str, action: str = "release", owner: str = "", *, profile: str = "production", ref: str = "main") -> None:
    check_claim(k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME), uid)
    dispatch_and_watch_enrollment(repo, action=action, claim_uid=uid, maintenance_run=owner, profile=profile, ref=ref)
    claim = check_claim(k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME), uid)
    if not approved(claim, annotation=approval_annotation(profile)):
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
    parser.add_argument("--maintenance-run", default="",
                        help="Existing pause run ID when resuming interrupted identity recovery.")
    parser.add_argument("--kubeconfig", help="Path to cluster kubeconfig.")
    parser.add_argument(
        "--repository",
        default=os.environ.get("REPOSITORY", DEFAULT_REPOSITORY),
        help=f"GitHub repository for enrollment workflow and variables (default: {DEFAULT_REPOSITORY}).",
    )
    parser.add_argument(
        "--profile",
        choices=["production", "recovery-test"],
        default="production",
        help="Environment profile (default: production).",
    )
    parser.add_argument(
        "--ref",
        default="main",
        help="Git ref when dispatching enrollment/deploy workflows (default: main).",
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
        help="Skip fresh-rebuild terraform/layers/03-identity state check and reconciliation.",
    )
    parser.add_argument(
        "--allow-empty-db",
        action="store_true",
        help="Allow restoring a backup whose SQLite database has 0 users.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompts (restore, replace, release/restrict/adopt; still prompts for age passphrase).",
    )
    parser.add_argument(
        "--helper-image",
        default=DEFAULT_HELPER_IMAGE,
        help=f"Temporary pod image used to write /app/data (default: {DEFAULT_HELPER_IMAGE}).",
    )
    parser.add_argument(
        "--identity",
        type=Path,
        help="Offline age private key file for decrypting recipient-encrypted backups.",
    )
    parser.add_argument("--request-timeout", default=DEFAULT_REQUEST_TIMEOUT)
    parser.add_argument("--rollout-timeout", default=DEFAULT_ROLLOUT_TIMEOUT)
    args = parser.parse_args(argv)
    if args.identity and not args.backup_file:
        parser.error("--identity requires a backup archive")
    if args.maintenance_run and (not args.resume_identity or not args.maintenance_run.isdecimal()):
        parser.error("--maintenance-run requires --resume-identity and a numeric pause run ID")
    if args.verify_only and (not args.backup_file or args.allow_empty_db or args.yes or args.skip_identity_reconcile):
        parser.error("--verify-only requires an archive and cannot be combined with restore overrides")
    if args.resume_identity and (args.allow_empty_db or args.yes or args.skip_identity_reconcile):
        parser.error("--resume-identity cannot be combined with restore overrides")
    if not args.backup_file and not args.resume_identity and (args.keep_restricted or args.release):
        parser.error("--release and --keep-restricted require an archive or --resume-identity")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    identity_file = args.identity.expanduser().resolve() if args.identity else None
    if args.verify_only:
        verify_only(Path(args.backup_file).expanduser().resolve(), identity_file=identity_file, profile=args.profile)
        return 0
    repo_root = Path(__file__).resolve().parents[1]
    require_tools("kubectl", "gh")
    kubeconfig = resolve_kubeconfig(args.kubeconfig, repo_root, profile=args.profile)
    k = Kubectl(kubeconfig, request_timeout=args.request_timeout)
    annotation = approval_annotation(args.profile)

    if args.resume_identity:
        claim = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
        uid = (claim or {}).get("metadata", {}).get("uid", "")
        check_claim(claim, uid)
        if approved(claim, annotation=annotation):
            raise RestoreError("Claim already approved. Resume is for interrupted, restricted restores only.")
        banner("RESUME IDENTITY ONLY", f"Kubeconfig: {kubeconfig}", f"Target PVC UID: {uid}",
               "The database, encryption key and volume will not be restored again.")
        if input("Type 'resume' to restrict access and reconcile identity: ").strip() != "resume":
            raise RestoreError("Cancelled by operator.")
        with maintenance(args.repository, uid, args.maintenance_run, profile=args.profile, ref=args.ref) as owner:
            restrict_access(k, args.repository, uid, owner, profile=args.profile, ref=args.ref)
            k.run("-n", NAMESPACE, "exec", f"deploy/{DEPLOYMENT}", "--", "/app/pocket-id", "healthcheck")
            reconcile_identity_for_fresh_rebuild(k, repo_root, args.repository, [], resume_mode=True, profile=args.profile)
            if should_release(args):
                publish(k, args.repository, uid, owner=owner, profile=args.profile, ref=args.ref)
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
        if not args.yes and input(f"Type '{action}' to {action} access for this claim: ").strip() != action:
            raise RestoreError("Cancelled by operator.")
        if args.restrict_only:
            restrict_access(k, args.repository, uid, profile=args.profile, ref=args.ref)
            print("Public access restricted.")
        else:
            publish(k, args.repository, uid, action, profile=args.profile, ref=args.ref)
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
            identity_file=identity_file,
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
            f"Encryption key:    {'MATCH' if key_matches else 'MISMATCH (will update SSM parameter via AWS CLI)'}",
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

        with maintenance(args.repository, uid, profile=args.profile, ref=args.ref) as owner:
            current = get_cluster_state(k)
            check_claim(current["pvc"], uid)
            if current["current_encryption_key_sha256"] != cluster_state["current_encryption_key_sha256"]:
                raise RestoreError("Encryption key changed while waiting for maintenance.")
            cluster_state = current
            restrict_access(k, args.repository, uid, owner, profile=args.profile, ref=args.ref)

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
                        repo_root=repo_root,
                        profile=args.profile,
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
                    secret_payload=secret_payload,
                    resume_mode=False,
                    profile=args.profile,
                    assume_yes=args.yes,
                )

            released = should_release(args)
            if released:
                publish(k, args.repository, uid, owner=owner, profile=args.profile, ref=args.ref)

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
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("\nAborted by user.", file=sys.stderr)
        raise SystemExit(130) from None
