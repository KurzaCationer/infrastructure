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
import datetime as dt
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from pocket import (
    ARGOCD_NAMESPACE,
    ARGOCD_OIDC_SECRET_NAME,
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
    banner,
    check_identity_state,
    helper_pod_manifest,
    inspect_sqlite_databases,
    maintenance,
    quiesce_pocket_id,
    require_tools,
    resolve_kubeconfig,
    safe_extract_tar,
    set_restrictive_permissions,
    sha256_bytes,
    sha256_file,
    state_managed_map,
)
from pocket import SQLITE_HEADER as SQLITE_HEADER
from pocket import MaintenanceError as BackupError

AGE_RECIPIENT = re.compile(r"^age1[0-9a-z]+$")
AGE_HEADER = b"age-encryption.org/v1\n"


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
    if is_inside_git_repo(resolved) or resolved.is_relative_to(Path(__file__).resolve().parents[1]):
        raise BackupError(
            f"Refusing to write backup inside a Git repository: {resolved}\n"
            "Choose a path outside the repository (default: ~/pocket-id-backups/)."
        )
    if resolved.exists():
        raise BackupError(f"Output file already exists: {resolved}")
    return resolved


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

    ext_secret = k.json("-n", NAMESPACE, "get", "externalsecret", EXTERNAL_SECRET_NAME, allow_not_found=True)
    ssm_refs: dict[str, str | None] = {
        "encryption_key_parameter_name": None,
        "api_key_parameter_name": None,
    }
    if ext_secret:
        for mapping in ext_secret.get("spec", {}).get("data", []):
            key_name = mapping.get("secretKey")
            param = (mapping.get("remoteRef") or {}).get("key")
            if key_name == "encryption-key":
                ssm_refs["encryption_key_parameter_name"] = param
            elif key_name == "api-key":
                ssm_refs["api_key_parameter_name"] = param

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
        "ssm_refs": ssm_refs,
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


def encrypt_with_age(bundle_path: Path, encrypted_path: Path, recipient: str | None = None) -> None:
    if recipient:
        if not AGE_RECIPIENT.fullmatch(recipient):
            raise BackupError("Invalid age public recipient (expected an age1... key).")
        print("Encrypting backup with offline age public recipient...", flush=True)
        proc = subprocess.run(
            ["age", "-r", recipient, "-o", str(encrypted_path), str(bundle_path)],
            check=False,
        )
    else:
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


def verify_age_header(encrypted_path: Path) -> None:
    with encrypted_path.open("rb") as handle:
        header = handle.read(len(AGE_HEADER))
    if header != AGE_HEADER:
        raise BackupError("Encrypted archive is missing the expected age header.")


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
    parser.add_argument("--repository", default=os.environ.get("REPOSITORY", DEFAULT_REPOSITORY),
                        help="GitHub repository for deployment maintenance.")
    parser.add_argument("--profile", choices=["production", "recovery-test"], default="production",
                        help="Environment profile (default: production).")
    parser.add_argument("--ref", default="main",
                        help="Git ref when dispatching maintenance workflows (default: main).")
    parser.add_argument("--kubeconfig", help="Path to cluster kubeconfig.")
    parser.add_argument(
        "--helper-image",
        default=DEFAULT_HELPER_IMAGE,
        help=f"Temporary pod image used to read /app/data (default: {DEFAULT_HELPER_IMAGE}).",
    )
    parser.add_argument(
        "--recipient",
        help="Encrypt non-interactively with an age public recipient (age1... / age1pq1...).",
    )
    parser.add_argument(
        "--no-maintenance-pause",
        action="store_true",
        help="Skip dispatching pause/resume workflows (caller must already hold the terraform-deploy lock).",
    )
    parser.add_argument(
        "--bootstrap-state",
        type=Path,
        help="Optional local bootstrap Terraform v4 state JSON for pre-encryption verification.",
    )
    parser.add_argument(
        "--identity-state",
        type=Path,
        help="Optional local identity Terraform v4 state JSON for pre-encryption verification.",
    )
    parser.add_argument(
        "--require-users",
        action="store_true",
        help="Fail instead of warning if the Pocket ID SQLite database has 0 users.",
    )
    parser.add_argument("--request-timeout", default=DEFAULT_REQUEST_TIMEOUT)
    parser.add_argument("--rollout-timeout", default=DEFAULT_ROLLOUT_TIMEOUT)
    args = parser.parse_args(argv)
    if bool(args.bootstrap_state) != bool(args.identity_state):
        parser.error("--bootstrap-state and --identity-state must be supplied together")
    if args.recipient and not AGE_RECIPIENT.fullmatch(args.recipient.strip()):
        parser.error("--recipient must be a valid age1... public key")
    if args.recipient:
        args.recipient = args.recipient.strip()
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    now = dt.datetime.now(dt.UTC)
    timestamp_slug = now.strftime("%Y%m%dT%H%M%SZ")
    created_at_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    tools = ("kubectl", "age") if args.no_maintenance_pause else ("kubectl", "age", "gh")
    require_tools(*tools)
    output_path = resolve_output_path(args.output, timestamp_slug)
    kubeconfig = resolve_kubeconfig(args.kubeconfig, repo_root, profile=args.profile)
    k = Kubectl(kubeconfig, request_timeout=args.request_timeout)

    print(f"Using kubeconfig: {kubeconfig}", flush=True)
    print(f"Target backup file: {output_path}", flush=True)

    pvc = k.json("-n", NAMESPACE, "get", "pvc", PVC_NAME)
    if not pvc:
        raise BackupError(f"PersistentVolumeClaim {NAMESPACE}/{PVC_NAME} not found.")
    uid = pvc["metadata"]["uid"]
    if args.no_maintenance_pause:
        return backup(args, k, output_path, created_at_utc, uid)
    with maintenance(args.repository, uid, profile=args.profile, ref=args.ref):
        return backup(args, k, output_path, created_at_utc, uid)


def backup(args, k: Kubectl, output_path: Path, created_at_utc: str, uid: str) -> int:
    metadata, secret_payload = collect_cluster_metadata_and_secrets(k)
    if metadata["pvc_uid"] != uid:
        raise BackupError("Pocket ID claim changed before backup.")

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
            if args.require_users or args.recipient:
                raise BackupError("Refusing to create automated backup with 0 users in Pocket ID database.")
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

        state_verified = False
        if args.bootstrap_state and args.identity_state:
            try:
                bootstrap = state_managed_map(args.bootstrap_state.read_bytes())
                identity = state_managed_map(args.identity_state.read_bytes())
                for label in check_identity_state(manifest, secret_payload, sqlite_dbs, bootstrap, identity):
                    print("PASS - " + label, flush=True)
                state_verified = True
            except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
                raise BackupError(f"Pre-encryption Terraform state verification failed: {exc}") from exc

        bundle_path = work_dir / "bundle.tar.gz"
        create_bundle_archive(bundle_path, data_tar_gz, manifest_path, secrets_path)
        set_restrictive_permissions(bundle_path)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        set_restrictive_permissions(output_path.parent, is_dir=True)
        tmp_encrypted = output_path.parent / f".{output_path.name}.{secrets.token_hex(4)}.tmp"
        try:
            encrypt_with_age(bundle_path, tmp_encrypted, recipient=args.recipient)
            set_restrictive_permissions(tmp_encrypted)
            os.replace(tmp_encrypted, output_path)
        except Exception:
            if tmp_encrypted.exists():
                tmp_encrypted.unlink()
            raise

        if args.recipient:
            verify_age_header(output_path)
            verification_note = (
                "Pre-encryption checks + age header verified (offline private key required to decrypt)"
            )
        else:
            verify_encrypted_backup(output_path, manifest, work_dir)
            verification_note = "Round-trip decryption, checksums and SQLite verified"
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
            f"State verified:   {'yes' if state_verified else 'no (run restore-pocket-id.py --verify-only)'}",
            f"Verification:     {verification_note}",
            f"Encryption key:   sha256:{manifest['fingerprints']['encryption_key_sha256'][:16]}... (included encrypted)",
            f"Argo CD OIDC key: {'included encrypted' if oidc_secret else 'not present in cluster'}",
            "",
            "Keep this archive and its key/passphrase outside GitHub.",
        )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BackupError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("\nAborted by user.", file=sys.stderr)
        raise SystemExit(130) from None
