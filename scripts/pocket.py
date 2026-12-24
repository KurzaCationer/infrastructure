"""Shared Pocket ID volume, archive and maintenance operations."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILE = "production"
DEFAULT_REPOSITORY = "KurzaCationer/infrastructure"
NAMESPACE = "pocket-id"
DEPLOYMENT = "pocket-id"
PVC_NAME = "pocket-id-data"
EXTERNAL_SECRET_NAME = "pocket-id"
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


APPROVAL_ANNOTATION = "infrastructure.kurza.nl/enrolled-uid"


def load_local_profile(profile: str = DEFAULT_PROFILE) -> dict[str, Any]:
    """Load non-secret settings from environments/<profile>.json without touching GitHub vars."""
    scripts_dir = str(REPO_ROOT / ".github" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import environment_profile as ep  # noqa: PLC0415

    return ep.load_profile(profile)


def default_kubeconfig(profile: str = DEFAULT_PROFILE) -> Path:
    data = load_local_profile(profile)
    return Path.home() / ".kube" / f"{data['clusterName']}.yaml"


def tf_data_dir(profile: str, layer: str) -> Path | None:
    """Keep production .terraform/ untouched when running local commands against recovery-test."""
    if profile == "production":
        return None
    return Path.home() / ".terraform-data" / f"recovery-test-{layer}"


def approval_annotation(profile: str = DEFAULT_PROFILE) -> str:
    return str(load_local_profile(profile)["enrollmentAnnotation"])


def approved(pvc, annotation: str | None = None):
    metadata = pvc.get("metadata", {})
    uid = metadata.get("uid")
    key = annotation or APPROVAL_ANNOTATION
    return (bool(uid) and not metadata.get("deletionTimestamp")
            and pvc.get("status", {}).get("phase") == "Bound"
            and (metadata.get("annotations") or {}).get(key) == uid)


class MaintenanceError(RuntimeError):
    """Raised when a backup step fails safely."""


POLL_INTERVAL_SECONDS = 15
NOT_FOUND_RETRY_LIMIT = 5
NOT_FOUND_RETRY_DELAY_SECONDS = 3


def _is_not_found_error(stderr: str) -> bool:
    return "404" in stderr or "not found" in stderr.lower()


def _watch_run_tty(repo: str, workflow: str, run_id: str) -> str:
    watch_cmd = [
        "gh", "run", "watch", run_id, "--repo", repo,
        "--exit-status", "--compact", "-i", "10",
    ]
    for attempt in range(NOT_FOUND_RETRY_LIMIT):
        watch = subprocess.run(watch_cmd, stderr=subprocess.PIPE, text=True)
        if watch.returncode == 0:
            return run_id
        stderr = (watch.stderr or "").strip()
        # GitHub occasionally returns HTTP 404 right after workflow_dispatch before
        # the run is indexed. Retry watching the same confirmed run_id without
        # re-dispatching.
        if attempt < NOT_FOUND_RETRY_LIMIT - 1 and _is_not_found_error(stderr):
            print(f"Workflow run {run_id} not visible yet; retrying watch...", flush=True)
            time.sleep(NOT_FOUND_RETRY_DELAY_SECONDS)
            continue
        if stderr:
            print(stderr, file=sys.stderr, flush=True)
        raise MaintenanceError(f"Check {workflow} run {run_id} in {repo}. Completion was not confirmed.")
    return run_id


def _poll_run_non_tty(repo: str, workflow: str, run_id: str) -> str:
    view_cmd = ["gh", "run", "view", run_id, "--repo", repo, "--json", "status,conclusion"]
    not_found_attempts = 0
    last_state: tuple[str, str] | None = None
    while True:
        view = subprocess.run(view_cmd, capture_output=True, text=True)
        if view.returncode != 0:
            stderr = (view.stderr or "").strip()
            if not_found_attempts < NOT_FOUND_RETRY_LIMIT - 1 and _is_not_found_error(stderr):
                not_found_attempts += 1
                print(f"Workflow run {run_id} not visible yet; retrying poll...", flush=True)
                time.sleep(NOT_FOUND_RETRY_DELAY_SECONDS)
                continue
            if stderr:
                print(stderr, file=sys.stderr, flush=True)
            raise MaintenanceError(f"Check {workflow} run {run_id} in {repo}. Completion was not confirmed.")

        not_found_attempts = 0
        try:
            payload = json.loads(view.stdout)
        except json.JSONDecodeError as exc:
            raise MaintenanceError(
                f"Unexpected JSON polling {workflow} run {run_id} in {repo}: {exc}"
            ) from None
        status = str((payload or {}).get("status") or "").lower()
        conclusion = str((payload or {}).get("conclusion") or "").lower()
        state = (status, conclusion)
        if state != last_state:
            detail = f"{status} ({conclusion or 'unknown'})" if status == "completed" else (status or "unknown")
            print(f"{workflow} run {run_id}: {detail}", flush=True)
            last_state = state

        if status == "completed":
            if conclusion == "success":
                return run_id
            raise MaintenanceError(
                f"Check {workflow} run {run_id} in {repo}. Run completed with conclusion '{conclusion or 'unknown'}'."
            )
        time.sleep(POLL_INTERVAL_SECONDS)


def dispatch(repo: str, workflow: str, *, ref: str = "main", **inputs: str) -> str:
    """Watch exactly the run returned by GitHub. Never retry an ambiguous dispatch."""
    command = [
        "gh", "api", "--method", "POST", f"repos/{repo}/actions/workflows/{workflow}/dispatches",
        "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-", "--jq", ".workflow_run_id",
    ]
    result = subprocess.run(command, input=json.dumps({"ref": ref, "inputs": inputs}),
                            capture_output=True, text=True)
    run_id = result.stdout.strip()
    if result.returncode or not run_id.isdecimal():
        raise MaintenanceError(f"Cannot confirm {workflow} dispatch. Inspect Actions in {repo} before retrying.")
    print(f"Watching {workflow} run {run_id} in {repo}", flush=True)
    if sys.stdout.isatty():
        return _watch_run_tty(repo, workflow, run_id)
    return _poll_run_non_tty(repo, workflow, run_id)


def dispatch_and_watch_enrollment(
    repo: str,
    action: str,
    claim_uid: str,
    maintenance_run: str = "",
    *,
    profile: str = DEFAULT_PROFILE,
    ref: str = "main",
) -> str:
    if profile == "recovery-test":
        if action not in {"pause", "restrict", "release"}:
            raise MaintenanceError(f"Action '{action}' is not supported by recovery-test.yml.")
        return dispatch(
            repo, "recovery-test.yml", ref=ref,
            action=f"enroll-{action}", claim_uid=claim_uid, maintenance_run=maintenance_run,
        )
    return dispatch(repo, "pocket-id-enrollment.yml", action=action, claim_uid=claim_uid,
                    maintenance_run=maintenance_run)


@contextlib.contextmanager
def maintenance(
    repo: str,
    uid: str,
    existing: str = "",
    *,
    profile: str = DEFAULT_PROFILE,
    ref: str = "main",
):
    # A resumed restore validates the owner and UID in its first restrict dispatch.
    owner = existing or dispatch_and_watch_enrollment(repo, "pause", uid, profile=profile, ref=ref)
    print(f"Maintenance run {owner}. Keep this ID for recovery.", flush=True)
    try:
        yield owner
    except BaseException:
        print(f"Check maintenance run {owner}. After recovery, resume via "
              f"{'recovery-test.yml (action=deploy)' if profile == 'recovery-test' else 'Deploy'} with "
              f"maintenance_run={owner}.", file=sys.stderr)
        raise
    else:
        if profile == "recovery-test":
            dispatch(repo, "recovery-test.yml", ref=ref, action="deploy", maintenance_run=owner)
        else:
            dispatch(repo, "deploy.yml", maintenance_run=owner)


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


def state_managed_map(raw: bytes | str) -> dict[tuple[str, str], dict[str, Any]]:
    data = json.loads(raw)
    if data.get("version") != 4 or not isinstance(data.get("resources"), list):
        raise MaintenanceError("Unsupported Terraform state format.")
    return {
        (r["type"], r["name"]): r["instances"][0]["attributes"]
        for r in data["resources"]
        if r["mode"] == "managed" and not r.get("module") and len(r["instances"]) == 1
    }


def check_identity_state(
    manifest: dict[str, Any],
    payload: dict[str, Any],
    dbs: list[dict[str, Any]],
    bootstrap: dict[tuple[str, str], dict[str, Any]],
    identity: dict[tuple[str, str], dict[str, Any]],
) -> list[str]:
    checks = []
    key = bootstrap["aws_ssm_parameter", "pocket_id_encryption"]
    if not (key["value"] and key["value"] == payload["encryption_key"]):
        raise MaintenanceError("FAIL - Encryption key matches bootstrap state")
    checks.append("Encryption key matches bootstrap state")
    if "ssm_refs" in manifest:
        if not (key["name"] and key["name"] == manifest["ssm_refs"]["encryption_key_parameter_name"]):
            raise MaintenanceError("FAIL - SSM encryption key parameter name matches")
        checks.append("SSM encryption key parameter name matches")
    else:
        checks.append("Legacy pre-SSM backup manifest (encryption key value verified)")
    group = identity["pocketid_group", "argocd_admins"]
    if not (group["id"] and any(d.get("argocd_admins_group_id") == group["id"] for d in dbs)):
        raise MaintenanceError("FAIL - Restored admin group matches identity state")
    checks.append("Restored admin group matches identity state")
    client = identity["pocketid_client", "argocd"]
    oidc = payload.get("argocd_oidc_client_secret")
    if not (
        oidc and client["client_id"] == "argocd"
        and oidc == client["client_secret"]
        == identity["aws_ssm_parameter", "argocd_client"]["value"]
        == identity["kubernetes_secret_v1", "argocd_oidc"]["data"]["client-secret"]
    ):
        raise MaintenanceError("FAIL - OIDC secret matches client, SSM and Kubernetes records in identity state")
    checks.append("OIDC secret matches client, SSM and Kubernetes records in identity state")
    return checks


def require_tools(*tools: str) -> None:
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        raise MaintenanceError(f"Required command(s) not found on PATH: {', '.join(missing)}")


def resolve_kubeconfig(
    explicit: str | None,
    repo_root: Path,
    *,
    profile: str = DEFAULT_PROFILE,
) -> Path:
    raw = explicit or os.environ.get("KUBECONFIG") or os.environ.get("KUBECONFIG_PATH")
    path = Path(raw).expanduser() if raw else default_kubeconfig(profile)
    if path.is_file() and path.stat().st_size > 0:
        return path

    if explicit or os.environ.get("KUBECONFIG"):
        raise MaintenanceError(f"Kubeconfig does not exist or is empty: {path}")

    result = subprocess.run([
        sys.executable, str(repo_root / "scripts" / "cluster.py"),
        "fetch", "--profile", profile, "--file", str(path),
    ])
    if result.returncode or not path.is_file() or path.stat().st_size == 0:
        raise MaintenanceError(f"Failed to retrieve kubeconfig at {path}")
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
            raise MaintenanceError(f"kubectl {' '.join(args)} failed (exit {result.returncode}): {stderr}")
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
    raise MaintenanceError("Timed out waiting for Pocket ID pods to terminate.")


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
        raise MaintenanceError(f"Deployment {NAMESPACE}/{DEPLOYMENT} not found.")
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

        print(f"Scaling {NAMESPACE}/deployment/{DEPLOYMENT} to 0 before volume maintenance...", flush=True)
        k.run("-n", NAMESPACE, "scale", f"deployment/{DEPLOYMENT}", "--replicas=0")
        scaled_down = True
        wait_for_zero_pocket_pods(k)
        print("Pocket ID stopped cleanly.", flush=True)

        yield progress
    finally:
        if not progress.safe_to_resume:
            for sig, prev in previous_handlers.items():
                signal.signal(sig, prev)
            raise MaintenanceError(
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
                raise MaintenanceError("Failed to cleanly resume service: " + "; ".join(resume_errors))


def helper_pod_manifest(pod_name: str, helper_image: str, read_only: bool) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": NAMESPACE,
            "labels": {
                "app.kubernetes.io/managed-by": "pocket-id-maintenance",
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


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> int:
    dest_resolved = dest_dir.resolve()
    file_count = 0
    with tarfile.open(archive_path, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            member_path = (dest_resolved / member.name).resolve()
            if member_path != dest_resolved and dest_resolved not in member_path.parents:
                raise MaintenanceError(f"Unsafe path in archive: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise MaintenanceError(f"Unsupported special file or link in archive: {member.name}")
            if member.isfile():
                file_count += 1
        tar.extractall(dest_resolved, filter="data")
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
                    raise MaintenanceError(f"SQLite integrity_check failed for {rel_path}: {rows}")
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
            raise MaintenanceError(f"SQLite inspection failed for {rel_path}: {exc}") from exc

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
        raise MaintenanceError("No SQLite database found inside /app/data archive.")
    return databases
