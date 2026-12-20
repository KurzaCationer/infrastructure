"""Guarded disaster-recovery state reset for a lost cluster.

Runs under the shared ``terraform-deploy`` Actions lock. Validates explicit
operator confirmations, verifies S3 bucket versioning is enabled, refuses to
run if the recorded Kubernetes API responds (including HTTP 401/403), archives
all present state objects to ``archive/<utc>/`` with SHA-256 verification,
writes empty valid Terraform v4 states, and resets ``cluster/deployment-status``
to ``disabled``.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import uuid

import yaml

import lifecycle

STATE_KEYS = (
    "cluster/terraform.tfstate",
    "bootstrap/terraform.tfstate",
    "identity/terraform.tfstate",
)
STATUS_KEY = lifecycle.KEY
ALL_KEYS = (*STATE_KEYS, STATUS_KEY)

TERRAFORM_VERSION = "1.17.3"
CONFIRMATION_VALUE = "reset-dead-cluster"
RECOVERY_VALUE = "verified"

UNREACHABLE_ERRNOS = {
    errno.ECONNREFUSED,
    errno.EHOSTUNREACH,
    errno.ENETUNREACH,
    errno.ETIMEDOUT,
}
if hasattr(errno, "EHOSTDOWN"):
    UNREACHABLE_ERRNOS.add(errno.EHOSTDOWN)

CLEANUP_CHECKLIST = """## Disaster-Recovery State Reset Complete

- **Archive location**: `s3://{bucket}/{archive_prefix}`
- **Archived objects**:
{archived_lines}
- **Reset Terraform states**:
{reset_lines}
- **Deployment status**: `disabled`

### Inspect External Side Effects Before Running `Deploy`

- [ ] **AWS SSM Parameter Store**: Inspect `/kurza-infrastructure/identity/` for orphan generated parameters from the lost installation (`pocket-id-encryption-key`, `pocket-id-provisioning-api-key`, `argocd-pocket-id-client-secret`). `02-bootstrap` and `03-identity` create them with `overwrite = true`, and `scripts/restore-pocket-id.py` reconciles the encryption key to match the backup.
- [ ] **Tailscale**: Remove stale node devices tagged `tag:kurza-cluster` and proxy devices tagged `tag:kurza-k8s-proxy`. Check that `svc:argocd` has no stale backends or approvals.
- [ ] **Cloudflare**: Review retained DNS records managed by `external-dns` (`kurza.nl`, `dylannas.nl`) and `external-dns-melanie` (`melanievandegraaf.nl`), and confirm the Pocket ID enrollment WAF rule is intact.
- [ ] **Hetzner**: Confirm the old project, server, and volumes are gone (no unexpected charges), and verify CAX21 capacity and Leap Micro ARM snapshot availability in `nbg1`.
- [ ] **Recovery next steps**: Dispatch **Deploy** manually on `main` (leave `rebuild_image` off unless a new snapshot is needed), keep Pocket ID restricted, restore with `python3 scripts/restore-pocket-id.py --identity /path/to/pocket-id-backup.agekey <archive.tar.gz.age> --keep-restricted`, verify sign-in, then release access.
"""


def aws(verb: str, *args: str) -> str:
    command = ["aws", "s3api", verb, "--bucket", os.environ["TF_STATE_BUCKET"], "--output", "json"]
    return subprocess.check_output([*command, *args], text=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def empty_state_bytes() -> bytes:
    payload = {
        "version": 4,
        "terraform_version": TERRAFORM_VERSION,
        "serial": 0,
        "lineage": str(uuid.uuid4()),
        "outputs": {},
        "resources": [],
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def validate_inputs() -> None:
    env = os.environ
    if env.get("PROFILE") == "test-ephemeral":
        import environment_profile
        environment_profile.require_ci_apply_authorization("test-ephemeral", env.get("REHEARSAL_ENV", ""), env=env)
    elif env.get("GITHUB_REF") != "refs/heads/main":
        sys.exit("Use main.")
    if env.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        sys.exit("Disaster-recovery reset requires a manual workflow_dispatch run.")
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        sys.exit("Start a fresh manual dispatch with current inputs.")
    if env.get("CONFIRMATION") != CONFIRMATION_VALUE or env.get("RECOVERY") != RECOVERY_VALUE:
        sys.exit(f"Type {CONFIRMATION_VALUE} and {RECOVERY_VALUE} exactly.")
    if not env.get("TF_STATE_BUCKET", "").strip():
        sys.exit("TF_STATE_BUCKET is required.")


def check_bucket_versioning() -> None:
    try:
        data = json.loads(aws("get-bucket-versioning"))
    except (subprocess.CalledProcessError, ValueError, TypeError):
        sys.exit("Could not verify S3 state bucket versioning. Reset blocked.")
    if not isinstance(data, dict) or data.get("Status") != "Enabled":
        sys.exit("S3 state bucket versioning must be Enabled before resetting state.")


def existing_keys() -> set[str]:
    present: set[str] = set()
    for prefix in ("cluster/", "bootstrap/", "identity/"):
        try:
            listing = json.loads(aws("list-objects-v2", "--prefix", prefix))
        except (subprocess.CalledProcessError, ValueError, TypeError):
            sys.exit(f"Could not list state bucket prefix {prefix}. Reset blocked.")
        if not isinstance(listing, dict):
            sys.exit(f"Unexpected listing response for {prefix}. Reset blocked.")
        for item in listing.get("Contents", []):
            key = item.get("Key") if isinstance(item, dict) else None
            if key in ALL_KEYS:
                present.add(key)
    return present


def extract_kubeconfig(cluster_state_path: Path) -> str | None:
    try:
        state = json.loads(cluster_state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        sys.exit("Could not parse cluster/terraform.tfstate. Reset blocked.")
    if not isinstance(state, dict) or state.get("version") != 4:
        sys.exit("Unsupported cluster/terraform.tfstate format. Reset blocked.")
    outputs = state.get("outputs")
    if not isinstance(outputs, dict):
        return None
    kube_output = outputs.get("kubeconfig")
    if not isinstance(kube_output, dict):
        return None
    value = kube_output.get("value")
    if isinstance(value, str) and value.strip():
        return value
    return None


def _is_unreachable_error(reason: object) -> bool:
    if isinstance(reason, (TimeoutError, socket.timeout, ConnectionRefusedError, socket.gaierror)):
        return True
    if isinstance(reason, OSError) and reason.errno in UNREACHABLE_ERRNOS:
        return True
    return False


def _write_temp_b64(directory: Path, name: str, value: str) -> str:
    path = directory / name
    data = base64.b64decode(value)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return str(path)


def probe_kubernetes_api(kubeconfig_yaml: str, *, timeout: int = 10) -> tuple[bool, str]:
    """Return ``(reachable, reason)`` for the cluster API recorded in kubeconfig.

    Fail closed: any HTTP response (including 401/403), TLS error, connection
    reset, or malformed kubeconfig is treated as reachable/unsafe to reset.
    """
    try:
        config = yaml.safe_load(kubeconfig_yaml)
        if not isinstance(config, dict):
            return True, "malformed kubeconfig"
        clusters = config.get("clusters") or []
        if not clusters or not isinstance(clusters[0], dict):
            return True, "missing cluster entry in kubeconfig"
        cluster = clusters[0].get("cluster") or {}
        server = str(cluster.get("server") or "").strip()
        parsed = urlparse(server)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            return True, "invalid Kubernetes API URL in kubeconfig"
    except (yaml.YAMLError, ValueError, TypeError, AttributeError):
        return True, "unparseable kubeconfig"

    with tempfile.TemporaryDirectory(prefix="dr-k8s-probe-") as tmp:
        tmp_dir = Path(tmp)
        context: ssl.SSLContext | None = None
        if parsed.scheme == "https":
            try:
                ca_data = cluster.get("certificate-authority-data")
                if isinstance(ca_data, str) and ca_data.strip():
                    ca_file = _write_temp_b64(tmp_dir, "ca.crt", ca_data)
                    context = ssl.create_default_context(cafile=ca_file)
                else:
                    context = ssl.create_default_context()

                users = config.get("users") or []
                user = users[0].get("user", {}) if users and isinstance(users[0], dict) else {}
                cert_data = user.get("client-certificate-data")
                key_data = user.get("client-key-data")
                if isinstance(cert_data, str) and isinstance(key_data, str) and cert_data.strip() and key_data.strip():
                    cert_file = _write_temp_b64(tmp_dir, "client.crt", cert_data)
                    key_file = _write_temp_b64(tmp_dir, "client.key", key_data)
                    context.load_cert_chain(certfile=cert_file, keyfile=key_file)
            except (ValueError, OSError, ssl.SSLError):
                return True, "could not load kubeconfig TLS credentials"

        url = server.rstrip("/") + "/version"
        req = Request(url, method="GET", headers={"Accept": "application/json"})
        try:
            with urlopen(req, timeout=timeout, context=context) as resp:
                return True, f"HTTP {resp.status}"
        except HTTPError as exc:
            return True, f"HTTP {exc.code}"
        except ssl.SSLError:
            return True, "TLS endpoint responded"
        except URLError as exc:
            if isinstance(exc.reason, ssl.SSLError):
                return True, "TLS endpoint responded"
            if isinstance(exc.reason, ConnectionResetError):
                return True, "connection reset by peer"
            if _is_unreachable_error(exc.reason):
                return False, type(exc.reason).__name__
            return True, f"unexpected transport error ({type(exc.reason).__name__})"
        except http.client.HTTPException:
            return True, "HTTP protocol response received"
        except OSError as exc:
            if isinstance(exc, ConnectionResetError):
                return True, "connection reset by peer"
            if _is_unreachable_error(exc):
                return False, type(exc).__name__
            return True, f"unexpected socket error ({type(exc).__name__})"


def verify_cluster_unreachable(cluster_state_path: Path | None) -> None:
    if cluster_state_path is None:
        print("No cluster/terraform.tfstate present; skipping Kubernetes API probe.", flush=True)
        return
    kubeconfig = extract_kubeconfig(cluster_state_path)
    if kubeconfig is None:
        print("No kubeconfig output in cluster/terraform.tfstate; skipping Kubernetes API probe.", flush=True)
        return
    reachable, reason = probe_kubernetes_api(kubeconfig)
    if reachable:
        sys.exit(
            f"Refusing disaster-recovery reset: the recorded Kubernetes API endpoint appears reachable ({reason}). "
            "Use Destroy for a live cluster."
        )
    print(f"Verified recorded Kubernetes API endpoint is unreachable ({reason}).", flush=True)


def archive_and_verify(present: list[str], archive_prefix: str, work_dir: Path) -> list[tuple[str, int]]:
    bucket = os.environ["TF_STATE_BUCKET"]
    archived: list[tuple[str, int]] = []
    for key in present:
        src_path = work_dir / ("src-" + key.replace("/", "_"))
        dst_path = work_dir / ("dst-" + key.replace("/", "_"))
        dst_key = archive_prefix + key

        aws("get-object", "--key", key, str(src_path))
        src_size = src_path.stat().st_size
        src_sha = sha256_file(src_path)

        aws("copy-object", "--copy-source", f"{bucket}/{key}", "--key", dst_key)
        aws("get-object", "--key", dst_key, str(dst_path))
        dst_size = dst_path.stat().st_size
        dst_sha = sha256_file(dst_path)

        if dst_size != src_size or dst_sha != src_sha:
            sys.exit(f"Archive verification failed for {key}. No active state was modified.")
        archived.append((key, src_size))
        print(f"Archived and verified {key} -> {dst_key} ({src_size} bytes)", flush=True)
    return archived


def write_empty_states(present_states: list[str], work_dir: Path) -> list[str]:
    reset_keys: list[str] = []
    for key in present_states:
        state_file = work_dir / ("empty-" + key.replace("/", "_"))
        state_file.write_bytes(empty_state_bytes())
        aws("put-object", "--key", key, "--body", str(state_file), "--server-side-encryption", "AES256")

        verify_file = work_dir / ("verify-" + key.replace("/", "_"))
        aws("get-object", "--key", key, str(verify_file))
        parsed = json.loads(verify_file.read_text(encoding="utf-8"))
        if parsed.get("version") != 4 or parsed.get("resources") != []:
            sys.exit(f"Could not verify empty v4 state written for {key}.")
        reset_keys.append(key)
        print(f"Reset {key} to empty Terraform v4 state.", flush=True)
    return reset_keys


def write_summary(archive_prefix: str, archived: list[tuple[str, int]], reset_keys: list[str]) -> None:
    archived_lines = "\n".join(f"  - `{key}` ({size} bytes)" for key, size in archived) or "  - _(none present)_"
    reset_lines = "\n".join(f"  - `{key}`" for key in reset_keys) or "  - _(none present)_"
    summary = CLEANUP_CHECKLIST.format(
        bucket=os.environ["TF_STATE_BUCKET"],
        archive_prefix=archive_prefix,
        archived_lines=archived_lines,
        reset_lines=reset_lines,
    )
    print(summary, flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(summary)


def reset() -> None:
    os.umask(0o077)
    validate_inputs()
    check_bucket_versioning()
    present = sorted(existing_keys())
    utc_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_prefix = f"archive/{utc_stamp}/"

    with tempfile.TemporaryDirectory(prefix="dr-reset-") as tmp:
        work_dir = Path(tmp)
        cluster_state_path: Path | None = None
        if "cluster/terraform.tfstate" in present:
            cluster_state_path = work_dir / "cluster.tfstate"
            aws("get-object", "--key", "cluster/terraform.tfstate", str(cluster_state_path))
        verify_cluster_unreachable(cluster_state_path)

        archived = archive_and_verify(present, archive_prefix, work_dir)
        present_states = [key for key in STATE_KEYS if key in present]
        reset_keys = write_empty_states(present_states, work_dir)
        lifecycle.write("disabled")
        write_summary(archive_prefix, archived, reset_keys)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("check-inputs", "reset"):
        sys.exit("Usage: dr_reset.py <check-inputs|reset>")
    if sys.argv[1] == "check-inputs":
        validate_inputs()
        print("Disaster-recovery reset inputs verified.", flush=True)
    else:
        reset()
