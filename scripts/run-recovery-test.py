#!/usr/bin/env python3
"""Run an end-to-end isolated sudden-loss recovery rehearsal from one command.

Drives the existing ``.github/workflows/recovery-test.yml`` actions alongside
local offline ``age`` verification, guarded Hetzner server-loss simulation,
production isolation diffing, and post-destroy leftover auditing. Never reads
production SSM parameters, never auto-destroys on failure or interrupt, and
stores resumable checkpoints and timing reports outside Git.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
CI_SCRIPTS_DIR = REPO_ROOT / ".github" / "scripts"
for _p in (str(SCRIPTS_DIR), str(CI_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dr_reset  # noqa: E402
import hetzner_availability as ha  # noqa: E402
import pocket  # noqa: E402

DEFAULT_AGE_KEY = Path.home() / "pocket-id-backups" / "recovery-test.agekey"
DEFAULT_RUNS_DIR = Path.home() / "pocket-id-backups" / "rehearsal-runs"
DEFAULT_BACKUPS_DIR = Path.home() / "pocket-id-backups" / "recovery-test"
STATE_KEYS = ("cluster/terraform.tfstate", "bootstrap/terraform.tfstate", "identity/terraform.tfstate")
STATUS_KEY = "cluster/deployment-status"
HETZNER_API = "https://api.hetzner.cloud/v1"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
TAILSCALE_API = "https://api.tailscale.com/api/v2"
WAF_ENTRY_PATH = "/rulesets/phases/http_request_firewall_custom/entrypoint"
PHASES = (
    "preflight",
    "prod_baseline",
    "initial_deploy",
    "initial_enrollment",
    "pre_loss_backup",
    "simulate_loss",
    "reset_dead_cluster",
    "recovery_deploy",
    "restore_data",
    "verify_login_and_release",
    "post_recovery_verify_and_backup",
    "prod_isolation_diff",
    "destroy_and_audit",
)


class RehearsalError(RuntimeError):
    """Raised when a recovery rehearsal phase fails safely."""


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def format_utc(ts: dt.datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def is_inside_git_repo(path: Path) -> bool:
    current = path.resolve()
    if not current.is_dir():
        current = current.parent
    return any((candidate / ".git").exists() for candidate in (current, *current.parents))


def ensure_outside_git(path: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    if is_inside_git_repo(resolved) or resolved.is_relative_to(REPO_ROOT):
        raise RehearsalError(f"Refusing to use {label} inside a Git repository: {resolved}")
    return resolved


def run_cmd(
    cmd: list[str],
    *,
    capture: bool = True,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        text=True,
        env=env,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RehearsalError(f"Command failed (exit {result.returncode}): {' '.join(cmd[:4])}: {detail}")
    return result


def http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    form_body: dict[str, str] | None = None,
    timeout: int = 30,
    allow_statuses: tuple[int, ...] = (),
    redact: tuple[str, ...] = (),
) -> tuple[int, Any]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if form_body is not None:
        data = urlencode(form_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    request = Request(url, method=method, data=data, headers=req_headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw.strip() else None)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        if exc.code in allow_statuses:
            try:
                parsed = json.loads(raw) if raw.strip() else None
            except ValueError:
                parsed = None
            return exc.code, parsed
        for secret in redact:
            if secret:
                raw = raw.replace(secret, "[redacted]")
        raise RehearsalError(f"HTTP {exc.code} from {method} {url}: {raw.strip()}") from None
    except (URLError, OSError, TimeoutError) as exc:
        detail = str(exc)
        for secret in redact:
            if secret:
                detail = detail.replace(secret, "[redacted]")
        raise RehearsalError(f"Network error calling {method} {url}: {detail}") from None


def fetch_http_no_redirect(url: str, *, timeout: int = 20) -> tuple[int, str, str]:
    """Return (status, location_header, body_snippet) without following redirects."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise RehearsalError(f"Invalid URL: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": "kurza-rehearsal/1.0"})
        resp = conn.getresponse()
        body = resp.read(4096).decode("utf-8", errors="replace")
        location = resp.getheader("Location") or ""
        return resp.status, location, body
    finally:
        conn.close()


def wait_for_http(
    url: str,
    *,
    expected_status: int = 200,
    expected_text: str | None = None,
    timeout_s: int = 180,
    interval_s: int = 5,
) -> tuple[int, str]:
    deadline = time.monotonic() + timeout_s
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status, _, body = fetch_http_no_redirect(url, timeout=15)
            if status == expected_status and (expected_text is None or expected_text in body):
                return status, body
            last = f"HTTP {status}"
        except (OSError, http.client.HTTPException, RehearsalError) as exc:
            last = str(exc)
        time.sleep(interval_s)
    raise RehearsalError(f"Timed out waiting for {url} (expected HTTP {expected_status}, last: {last}).")


def check_direct_origin_blocked(ip: str, host: str, *, timeout: int = 6) -> bool:
    """Return True when direct HTTP/HTTPS access to the node IP does not serve the site."""
    target = f"[{ip}]" if ":" in ip else ip
    for port, scheme in ((80, "http"), (443, "https")):
        try:
            if scheme == "https":
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    ip, port, timeout=timeout, context=ctx
                )
            else:
                conn = http.client.HTTPConnection(ip, port, timeout=timeout)
            try:
                conn.request("GET", "/", headers={"Host": host})
                resp = conn.getresponse()
                resp.read(256)
                if resp.status < 500:
                    raise RehearsalError(
                        f"Direct origin {scheme}://{target}:{port} responded HTTP {resp.status} for Host={host}."
                    )
            finally:
                conn.close()
        except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError):
            continue
    return True


def resolve_git_ref(explicit_ref: str | None) -> tuple[str, str]:
    """Return (ref, head_sha) after confirming the ref is pushed on origin."""
    head_sha = run_cmd(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"]).stdout.strip()
    if explicit_ref:
        ref = explicit_ref.strip()
        probe = run_cmd(
            ["git", "-C", str(REPO_ROOT), "ls-remote", "--exit-code", "origin",
             f"refs/heads/{ref}", f"refs/tags/{ref}"],
            check=False,
        )
        if probe.returncode != 0:
            raise RehearsalError(f"Ref '{ref}' was not found as a branch or tag on origin.")
        return ref, head_sha

    branch = run_cmd(["git", "-C", str(REPO_ROOT), "symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    ref = branch.stdout.strip()
    if branch.returncode != 0 or not ref:
        raise RehearsalError("HEAD is detached. Pass --ref <branch-or-tag> pointing to a pushed ref on origin.")
    remote = run_cmd(
        ["git", "-C", str(REPO_ROOT), "ls-remote", "--exit-code", "--heads", "origin", ref],
        check=False,
    )
    if remote.returncode != 0 or not remote.stdout.strip():
        raise RehearsalError(f"Branch '{ref}' is not pushed to origin. Push it first or pass --ref.")
    remote_sha = remote.stdout.split()[0].strip()
    if remote_sha != head_sha:
        raise RehearsalError(
            f"Local HEAD ({head_sha[:8]}) does not match origin/{ref} ({remote_sha[:8]}). "
            "Push your changes first or pass --ref."
        )
    return ref, head_sha


def s3_head_object(bucket: str, key: str, region: str) -> dict[str, str] | None:
    proc = run_cmd(
        ["aws", "s3api", "head-object", "--bucket", bucket, "--key", key, "--region", region, "--output", "json"],
        check=False,
    )
    if proc.returncode != 0:
        if "404" in proc.stderr or "Not Found" in proc.stderr or "NoSuchKey" in proc.stderr:
            return None
        raise RehearsalError(f"aws s3api head-object failed for s3://{bucket}/{key}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    return {
        "etag": str(data.get("ETag") or "").strip('"'),
        "version_id": str(data.get("VersionId") or ""),
    }


def s3_read_text(bucket: str, key: str, region: str) -> str | None:
    if s3_head_object(bucket, key, region) is None:
        return None
    proc = run_cmd(["aws", "s3", "cp", f"s3://{bucket}/{key}", "-", "--region", region, "--only-show-errors"])
    return proc.stdout


def s3_list_keys(bucket: str, prefix: str, region: str) -> list[str]:
    proc = run_cmd(
        ["aws", "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix,
         "--region", region, "--output", "json"],
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return sorted(str(item["Key"]) for item in data.get("Contents", []) if isinstance(item, dict) and item.get("Key"))


def s3_download(bucket: str, key: str, dest: Path, region: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    pocket.set_restrictive_permissions(dest.parent, is_dir=True)
    run_cmd(["aws", "s3", "cp", f"s3://{bucket}/{key}", str(dest), "--region", region, "--only-show-errors"])
    pocket.set_restrictive_permissions(dest)


def read_ssm_rehearsal_secret(param_name: str, region: str, prefix: str) -> str:
    """Read a secret strictly under the recovery-test SSM prefix."""
    normalized_prefix = prefix.rstrip("/") + "/"
    if not param_name.startswith(normalized_prefix) or param_name.startswith("/kurza-infrastructure/"):
        raise RehearsalError(f"Refusing to read SSM parameter outside {normalized_prefix}: {param_name}")
    proc = run_cmd(
        ["aws", "ssm", "get-parameter", "--region", region, "--name", param_name,
         "--with-decryption", "--query", "Parameter.Value", "--output", "text"],
    )
    value = proc.stdout.strip()
    if not value:
        raise RehearsalError(f"SSM parameter {param_name} is empty.")
    return value


def extract_managed_count(raw_state: str | None) -> int:
    if not raw_state or not raw_state.strip():
        return 0
    state = json.loads(raw_state)
    if state.get("version") != 4 or not isinstance(state.get("resources"), list):
        raise RehearsalError("Unsupported Terraform state format.")
    return sum(
        1 for res in state["resources"]
        if res.get("mode") == "managed" and res.get("instances")
    )


def extract_server_info(raw_cluster_state: str, expected_name: str) -> dict[str, Any]:
    state = json.loads(raw_cluster_state)
    servers = [
        inst.get("attributes") or {}
        for res in state.get("resources", [])
        if res.get("mode") == "managed" and res.get("type") == "hcloud_server"
        for inst in res.get("instances", [])
    ]
    if len(servers) != 1:
        raise RehearsalError(f"Expected exactly 1 hcloud_server in recovery-test state; found {len(servers)}.")
    attrs = servers[0]
    name = str(attrs.get("name") or "")
    server_id = str(attrs.get("id") or "")
    if not server_id.isdecimal():
        raise RehearsalError(f"Unexpected Hetzner server ID in state: {server_id!r}")
    if name != expected_name and not name.startswith(expected_name + "-"):
        raise RehearsalError(
            f"Refusing server action: state server name '{name}' does not match '{expected_name}'."
        )
    kubeconfig = ((state.get("outputs") or {}).get("kubeconfig") or {}).get("value")
    return {
        "id": int(server_id),
        "name": name,
        "ipv4": str(attrs.get("ipv4_address") or ""),
        "ipv6": str(attrs.get("ipv6_address") or ""),
        "location": str(attrs.get("location") or ""),
        "kubeconfig": str(kubeconfig) if isinstance(kubeconfig, str) else "",
    }


def resolve_dns_addresses(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return sorted({str(info[4][0]) for info in infos if info and info[4]})


def snapshot_production_baseline(prod_profile: dict[str, Any]) -> dict[str, Any]:
    bucket = str(prod_profile["tfStateBucket"])
    region = str(prod_profile["awsRegion"])
    states = {key: s3_head_object(bucket, key, region) for key in (*STATE_KEYS, STATUS_KEY)}
    pocket_host = str(prod_profile["pocketHost"])
    status_code, _, _ = fetch_http_no_redirect(f"https://{pocket_host}/.well-known/openid-configuration")
    hosts = {pocket_host}
    for acct in prod_profile["accounts"].values():
        for zone in acct["zones"]:
            hosts.add(str(zone["name"]))
    dns = {host: resolve_dns_addresses(host) for host in sorted(hosts)}
    return {"states": states, "pocket_http_status": status_code, "dns": dns}


def diff_production_snapshots(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    for key in sorted(set(baseline["states"]) | set(current["states"])):
        if baseline["states"].get(key) != current["states"].get(key):
            diffs.append(f"Production S3 metadata changed for {key}: {baseline['states'].get(key)} -> {current['states'].get(key)}")
    if baseline["pocket_http_status"] != current["pocket_http_status"]:
        diffs.append(
            f"Production Pocket ID HTTP status changed: {baseline['pocket_http_status']} -> {current['pocket_http_status']}"
        )
    for host in sorted(set(baseline["dns"]) | set(current["dns"])):
        if baseline["dns"].get(host) != current["dns"].get(host):
            diffs.append(f"Production DNS changed for {host}: {baseline['dns'].get(host)} -> {current['dns'].get(host)}")
    return diffs


def choose_location_input(
    explicit_location: str | None,
    available_locations: tuple[str, ...] | None,
) -> str:
    if explicit_location:
        return explicit_location
    if available_locations and len(available_locations) == 1:
        return available_locations[0]
    return "auto"


def check_rehearsal_availability(
    test_profile: dict[str, Any],
    *,
    explicit_location: str | None,
    skip: bool,
    prompt_fn: Callable[[str], str] = input,
) -> str:
    if skip:
        print("Skipping Hetzner availability check (--skip-availability-check).", flush=True)
        return explicit_location or "auto"
    locations = tuple(test_profile["allowedLocations"])
    server_type = str(test_profile["serverType"])
    if explicit_location:
        locations = (explicit_location,)
    try:
        report = ha.check_availability(server_type=server_type, locations=locations)
    except ha.AvailabilityError as exc:
        print(f"WARNING: Could not check Hetzner availability via radar.iodev.org ({exc}).", file=sys.stderr)
        answer = prompt_fn("Continue anyway and rely on Hetzner API fallback? [y/N]: ").strip().lower()
        if answer not in {"y", "yes"}:
            raise RehearsalError("Aborted because Hetzner availability could not be verified.") from None
        return explicit_location or "auto"

    print(report.summary(), flush=True)
    if not report.any_available:
        raise RehearsalError(
            f"Hetzner {server_type} is reported out of stock across {', '.join(locations)}. "
            "Retry later or pass --skip-availability-check."
        )
    chosen = choose_location_input(explicit_location, report.available_locations)
    print(f"Selected deploy location input: {chosen}", flush=True)
    return chosen


def verify_rehearsal_clean(test_profile: dict[str, Any]) -> None:
    bucket = str(test_profile["tfStateBucket"])
    region = str(test_profile["awsRegion"])
    raw_status = s3_read_text(bucket, STATUS_KEY, region)
    status = raw_status.strip() if raw_status else "disabled"
    if status != "disabled":
        raise RehearsalError(
            f"recovery-test deployment status is '{status}' (expected 'disabled'). "
            "Use --resume <run-id> or run recovery-test.yml action=destroy first."
        )
    non_empty = []
    for key in STATE_KEYS:
        count = extract_managed_count(s3_read_text(bucket, key, region))
        if count:
            non_empty.append(f"{key} ({count} managed resource(s))")
    if non_empty:
        raise RehearsalError(
            "recovery-test state is not empty: " + ", ".join(non_empty) + ". "
            "Use --resume <run-id> or clean up with recovery-test.yml action=destroy first."
        )


HETZNER_CLUSTER_SIDECARS = (
    ("hcloud_firewall", "firewalls", "firewall"),
    ("hcloud_network", "networks", "network"),
    ("hcloud_placement_group", "placement_groups", "placement_group"),
    ("hcloud_ssh_key", "ssh_keys", "ssh_key"),
)


def delete_verified_server(server_info: dict[str, Any], hcloud_token: str) -> None:
    sid = server_info["id"]
    expected_name = server_info["name"]
    headers = {"Authorization": f"Bearer {hcloud_token}"}
    _, payload = http_json("GET", f"{HETZNER_API}/servers/{sid}", headers=headers, redact=(hcloud_token,))
    server = (payload or {}).get("server") or {}
    if server.get("id") != sid or server.get("name") != expected_name:
        raise RehearsalError(
            f"Hetzner server verification mismatch for ID {sid}: got id={server.get('id')!r}, name={server.get('name')!r}."
        )
    http_json("DELETE", f"{HETZNER_API}/servers/{sid}", headers=headers, redact=(hcloud_token,))
    print(f"Deleted Hetzner server '{expected_name}' (id={sid}).", flush=True)


def delete_verified_cluster_sidecars(raw_cluster_state: str, expected_name: str, hcloud_token: str) -> list[str]:
    """Delete dead cluster's Hetzner firewall/network/placement_group/ssh_key and orphaned CSI volumes.

    Because the rehearsal rebuilds into the same isolated Hetzner project after
    simulated project loss, leaving these named resources behind causes
    `uniqueness_error` during `recovery_deploy`.
    """
    state = json.loads(raw_cluster_state)
    headers = {"Authorization": f"Bearer {hcloud_token}"}
    deleted: list[str] = []

    for tf_type, endpoint, item_key in HETZNER_CLUSTER_SIDECARS:
        for res in state.get("resources", []):
            if res.get("mode") != "managed" or res.get("type") != tf_type:
                continue
            for inst in res.get("instances", []):
                attrs = inst.get("attributes") or {}
                rid_raw = str(attrs.get("id") or "")
                name = str(attrs.get("name") or "")
                if not rid_raw.isdecimal():
                    continue
                if name != expected_name and not name.startswith(expected_name + "-"):
                    raise RehearsalError(
                        f"Refusing {tf_type} cleanup: name '{name}' does not match '{expected_name}'."
                    )
                rid = int(rid_raw)
                status, payload = http_json(
                    "GET", f"{HETZNER_API}/{endpoint}/{rid}",
                    headers=headers, allow_statuses=(404,), redact=(hcloud_token,),
                )
                if status == 404:
                    continue
                item = (payload or {}).get(item_key) or {}
                if item.get("id") != rid or item.get("name") != name:
                    raise RehearsalError(
                        f"Hetzner {tf_type} verification mismatch for ID {rid}: "
                        f"got id={item.get('id')!r}, name={item.get('name')!r}."
                    )
                http_json(
                    "DELETE", f"{HETZNER_API}/{endpoint}/{rid}",
                    headers=headers, allow_statuses=(404,), redact=(hcloud_token,),
                )
                deleted.append(f"{endpoint}/{name}")
                print(f"Deleted dead cluster Hetzner {item_key} '{name}' (id={rid}).", flush=True)

    _, vol_data = http_json("GET", f"{HETZNER_API}/volumes", headers=headers, redact=(hcloud_token,))
    for vol in (vol_data or {}).get("volumes", []):
        if vol.get("server") is not None:
            continue
        labels = vol.get("labels") or {}
        vname = str(vol.get("name") or "")
        vid = vol.get("id")
        if vid and (labels.get("csi.hetzner.cloud/managed") == "true" or vname.startswith("pvc-")):
            http_json(
                "DELETE", f"{HETZNER_API}/volumes/{vid}",
                headers=headers, allow_statuses=(404,), redact=(hcloud_token,),
            )
            deleted.append(f"volumes/{vname}")
            print(f"Deleted orphaned Hetzner CSI volume '{vname}' (id={vid}).", flush=True)
    return deleted


def wait_for_api_unreachable(kubeconfig_yaml: str, *, timeout_s: int = 180, interval_s: int = 5) -> str:
    deadline = time.monotonic() + timeout_s
    last_reason = "still reachable"
    while time.monotonic() < deadline:
        reachable, reason = dr_reset.probe_kubernetes_api(kubeconfig_yaml, timeout=8)
        if not reachable:
            return reason
        last_reason = reason
        time.sleep(interval_s)
    raise RehearsalError(f"Rehearsal Kubernetes API stayed reachable after server deletion ({last_reason}).")


def audit_leftovers(
    test_profile: dict[str, Any],
    *,
    prompt_fn: Callable[[str], str] = input,
) -> dict[str, Any]:
    region = str(test_profile["awsRegion"])
    prefix = str(test_profile["parameterPrefix"])
    cluster_name = str(test_profile["clusterName"])
    ts_cfg = test_profile["tailscale"]
    zone_name = str(next(iter(test_profile["accounts"].values()))["zones"][0]["name"])
    waf_ref = str(test_profile["wafRuleRef"])
    result: dict[str, Any] = {}

    hcloud_token = read_ssm_rehearsal_secret(f"{prefix}/provisioning/hcloud-token", region, prefix)
    hcloud_headers = {"Authorization": f"Bearer {hcloud_token}"}
    _, servers_data = http_json("GET", f"{HETZNER_API}/servers", headers=hcloud_headers, redact=(hcloud_token,))
    _, volumes_data = http_json("GET", f"{HETZNER_API}/volumes", headers=hcloud_headers, redact=(hcloud_token,))
    leftover_servers = [s.get("name") for s in (servers_data or {}).get("servers", [])]
    leftover_volumes = [v.get("name") for v in (volumes_data or {}).get("volumes", [])]
    result["hetzner"] = {"servers": leftover_servers, "volumes": leftover_volumes}

    dns_token = read_ssm_rehearsal_secret(f"{prefix}/networking/cloudflare-external-dns-token", region, prefix)
    dns_headers = {"Authorization": f"Bearer {dns_token}"}
    _, zones_data = http_json("GET", f"{CLOUDFLARE_API}/zones?name={zone_name}", headers=dns_headers, redact=(dns_token,))
    zones = (zones_data or {}).get("result") or []
    if len(zones) != 1:
        raise RehearsalError(f"Expected 1 Cloudflare zone for {zone_name}; found {len(zones)}.")
    zone_id = str(zones[0]["id"])
    _, rec_data = http_json(
        "GET", f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records?per_page=100",
        headers=dns_headers, redact=(dns_token,),
    )
    txt_owner = str(next(iter(test_profile["accounts"].values()))["txtOwnerId"])
    rehearsal_hosts = {str(test_profile["pocketHost"]), str(test_profile["probeHost"])}
    leftover_dns = [
        f"{r.get('type')} {r.get('name')}"
        for r in (rec_data or {}).get("result", [])
        if r.get("name") in rehearsal_hosts
        or txt_owner in str(r.get("content") or "")
        or any(h in str(r.get("name") or "") for h in rehearsal_hosts)
    ]

    waf_token = read_ssm_rehearsal_secret(f"{prefix}/provisioning/cf-waf-token", region, prefix)
    waf_status, waf_data = http_json(
        "GET", f"{CLOUDFLARE_API}/zones/{zone_id}{WAF_ENTRY_PATH}",
        headers={"Authorization": f"Bearer {waf_token}"},
        allow_statuses=(404,), redact=(waf_token,),
    )
    waf_present = False
    if waf_status == 200:
        rules = ((waf_data or {}).get("result") or {}).get("rules") or []
        waf_present = any(r.get("ref") == waf_ref for r in rules)
    result["cloudflare"] = {"dns_records": leftover_dns, "waf_rule_present": waf_present}

    ts_tags = {
        str(ts_cfg["nodeTag"]),
        str(ts_cfg["operatorTag"]),
        str(ts_cfg["proxyTag"]),
        str(ts_cfg["ingressTag"]),
    }
    ts_service = str(ts_cfg["serviceName"])
    try:
        ts_id = read_ssm_rehearsal_secret(f"{prefix}/networking/tailscale-operator-client-id", region, prefix)
        ts_secret = read_ssm_rehearsal_secret(f"{prefix}/networking/tailscale-operator-client-secret", region, prefix)
        _, token_data = http_json(
            "POST", f"{TAILSCALE_API}/oauth/token",
            form_body={"grant_type": "client_credentials", "client_id": ts_id, "client_secret": ts_secret},
            redact=(ts_secret,),
        )
        access_token = str((token_data or {}).get("access_token") or "")
        ts_headers = {"Authorization": f"Bearer {access_token}"}
        dev_code, dev_data = http_json(
            "GET", f"{TAILSCALE_API}/tailnet/-/devices",
            headers=ts_headers, allow_statuses=(401, 403), redact=(access_token,),
        )
        svc_code, svc_data = http_json(
            "GET", f"{TAILSCALE_API}/tailnet/-/services",
            headers=ts_headers, allow_statuses=(401, 403), redact=(access_token,),
        )
        if dev_code == 200 and svc_code == 200:
            leftover_devices = [
                str(d.get("hostname") or d.get("name"))
                for d in (dev_data or {}).get("devices", [])
                if ts_tags.intersection(d.get("tags") or [])
                or cluster_name in str(d.get("hostname") or "")
            ]
            services = (svc_data or {}).get("vipServices") or (svc_data or {}).get("services") or []
            ts_service_bare = ts_service.removeprefix("svc:")
            leftover_services = [
                str(s.get("name"))
                for s in services
                if str(s.get("name") or "") in {ts_service, ts_service_bare}
            ]
            result["tailscale"] = {
                "checked": "auto",
                "devices": leftover_devices,
                "services": leftover_services,
            }
        else:
            raise RehearsalError(f"Tailscale read API returned HTTP {dev_code}/{svc_code}")
    except RehearsalError as exc:
        print(f"Tailscale auto-audit unavailable ({exc}). Check manually in the Tailscale admin console.")
        answer = prompt_fn(
            f"Confirm zero leftover devices ({', '.join(sorted(ts_tags))}) and no backends on {ts_service}? [y/N]: "
        ).strip().lower()
        result["tailscale"] = {"checked": "manual", "confirmed_clean": answer in {"y", "yes"}}

    return result


@dataclass
class RunPaths:
    run_dir: Path
    state_file: Path
    report_file: Path


class RehearsalRunner:
    def __init__(
        self,
        args: argparse.Namespace,
        *,
        test_profile: dict[str, Any] | None = None,
        prod_profile: dict[str, Any] | None = None,
        prompt_fn: Callable[[str], str] = input,
    ) -> None:
        self.args = args
        self.test_profile = test_profile or pocket.load_local_profile("recovery-test")
        self.prod_profile = prod_profile or pocket.load_local_profile("production")
        self.prompt_fn = prompt_fn
        self.state: dict[str, Any] = {}
        self.paths: RunPaths | None = None

    def _save(self) -> None:
        assert self.paths is not None
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        pocket.set_restrictive_permissions(self.paths.run_dir, is_dir=True)
        tmp = self.paths.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
        pocket.set_restrictive_permissions(tmp)
        os.replace(tmp, self.paths.state_file)

    def _init_or_load_state(self) -> None:
        runs_dir = ensure_outside_git(self.args.runs_dir, "--runs-dir")
        if self.args.resume:
            run_id = self.args.resume.strip()
            run_dir = runs_dir / run_id
            state_file = run_dir / "state.json"
            if not state_file.is_file():
                raise RehearsalError(f"Checkpoint file not found: {state_file}")
            self.paths = RunPaths(run_dir=run_dir, state_file=state_file, report_file=run_dir / "report.md")
            self.state = json.loads(state_file.read_text(encoding="utf-8"))
            return

        run_id = f"{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
        run_dir = runs_dir / run_id
        self.paths = RunPaths(run_dir=run_dir, state_file=run_dir / "state.json", report_file=run_dir / "report.md")
        backups_dir = ensure_outside_git(self.args.backups_dir, "--backups-dir")
        age_key = ensure_outside_git(self.args.age_key, "--age-key")
        kubeconfig = (self.args.kubeconfig or pocket.default_kubeconfig("recovery-test")).expanduser().resolve()
        self.state = {
            "run_id": run_id,
            "repository": self.args.repository,
            "ref": "",
            "head_sha": "",
            "age_key_path": str(age_key),
            "backups_dir": str(backups_dir),
            "kubeconfig_path": str(kubeconfig),
            "location_override": self.args.location,
            "skip_availability_check": bool(self.args.skip_availability_check),
            "completed_phases": [],
            "phase_timings": {},
            "operator_wait_recovery_s": 0.0,
            "workflow_runs": [],
            "t0_utc": None,
            "t1_utc": None,
        }

    def _pause_for_operator(self, instructions: list[str], *, count_in_recovery: bool = False) -> float:
        pocket.banner("OPERATOR ACTION REQUIRED", *instructions)
        start = time.monotonic()
        self.prompt_fn("Press Enter once done to continue (Ctrl-C to stop and resume later)...")
        waited = time.monotonic() - start
        if count_in_recovery:
            self.state["operator_wait_recovery_s"] = float(self.state.get("operator_wait_recovery_s", 0.0)) + waited
            self._save()
        return waited

    def _dispatch_rehearsal(self, action: str, **inputs: str) -> str:
        run_id = pocket.dispatch(
            self.state["repository"],
            "recovery-test.yml",
            ref=self.state["ref"],
            action=action,
            **inputs,
        )
        self.state.setdefault("workflow_runs", []).append({"action": action, "run_id": run_id})
        self._save()
        return run_id

    def _capture_and_verify_backup(self) -> dict[str, str]:
        bucket = str(self.test_profile["backupBucket"])
        region = str(self.test_profile["awsRegion"])
        before = set(s3_list_keys(bucket, "pocket-id/", region))
        self._dispatch_rehearsal("backup")
        after = set(s3_list_keys(bucket, "pocket-id/", region))
        new_keys = sorted(after - before)
        if not new_keys:
            raise RehearsalError(f"No new backup archive appeared under s3://{bucket}/pocket-id/.")
        s3_key = new_keys[-1]
        local_path = Path(self.state["backups_dir"]) / Path(s3_key).name
        s3_download(bucket, s3_key, local_path, region)
        run_cmd(
            [
                sys.executable,
                str(SCRIPTS_DIR / "restore-pocket-id.py"),
                "--verify-only",
                "--profile", "recovery-test",
                "--identity", self.state["age_key_path"],
                str(local_path),
            ],
            capture=False,
        )
        return {
            "s3_key": s3_key,
            "local_path": str(local_path),
            "sha256": pocket.sha256_file(local_path),
        }

    def _run_phase(self, phase: str) -> None:
        assert self.paths is not None
        started = utc_now()
        t_start = time.monotonic()
        waited = 0.0
        pocket.banner(f"PHASE: {phase}", f"Run ID: {self.state['run_id']}")

        if phase == "preflight":
            pocket.require_tools("git", "gh", "aws", "age", "kubectl", "terraform")
            age_key = Path(self.state["age_key_path"])
            if not age_key.is_file():
                raise RehearsalError(f"Offline age private key not found: {age_key}")
            ref, head_sha = resolve_git_ref(self.args.ref)
            self.state["ref"] = ref
            self.state["head_sha"] = head_sha
            verify_rehearsal_clean(self.test_profile)
            loc = check_rehearsal_availability(
                self.test_profile,
                explicit_location=self.state.get("location_override"),
                skip=bool(self.state.get("skip_availability_check")),
                prompt_fn=self.prompt_fn,
            )
            self.state["initial_location_input"] = loc
            pocket.banner(
                "REHEARSAL PLAN",
                f"Repository:    {self.state['repository']}",
                f"Git ref:       {ref} ({head_sha[:8]})",
                f"Test bucket:   {self.test_profile['tfStateBucket']}",
                f"Backup bucket: {self.test_profile['backupBucket']}",
                f"Test domain:   {self.test_profile['pocketHost']} / {self.test_profile['probeHost']}",
                f"age key:       {age_key}",
                f"Run dir:       {self.paths.run_dir}",
            )
            if not self.args.yes:
                confirm = self.prompt_fn("Type 'run-recovery-test' to start the sudden-loss rehearsal: ").strip()
                if confirm != "run-recovery-test":
                    raise RehearsalError("Rehearsal cancelled by operator.")
            self._save()

        elif phase == "prod_baseline":
            self.state["prod_baseline"] = snapshot_production_baseline(self.prod_profile)

        elif phase == "initial_deploy":
            loc_input = str(self.state.get("initial_location_input") or "auto")
            self._dispatch_rehearsal("deploy", location=loc_input)
            kubeconfig = self.state["kubeconfig_path"]
            run_cmd([sys.executable, str(SCRIPTS_DIR / "cluster.py"), "fetch", "--profile", "recovery-test", "--file", kubeconfig], capture=False)
            run_cmd([sys.executable, str(SCRIPTS_DIR / "cluster.py"), "check", "--profile", "recovery-test", "--file", kubeconfig], capture=False)
            probe_host = str(self.test_profile["probeHost"])
            redir_status, redir_loc, _ = fetch_http_no_redirect(f"http://{probe_host}/")
            if redir_status not in {301, 302, 307, 308} or not redir_loc.startswith("https://"):
                raise RehearsalError(f"Expected HTTP->HTTPS redirect on http://{probe_host}/, got {redir_status} ({redir_loc!r}).")
            wait_for_http(f"https://{probe_host}/", expected_status=200, expected_text="recovery-test-probe-ok")
            raw_cluster = s3_read_text(str(self.test_profile["tfStateBucket"]), "cluster/terraform.tfstate", str(self.test_profile["awsRegion"]))
            assert raw_cluster is not None
            info = extract_server_info(raw_cluster, str(self.test_profile["clusterName"]))
            self.state["initial_location"] = info["location"]
            if info["ipv4"]:
                check_direct_origin_blocked(info["ipv4"], probe_host)
            if info["ipv6"]:
                check_direct_origin_blocked(info["ipv6"], probe_host)

        elif phase == "initial_enrollment":
            pocket_host = str(self.test_profile["pocketHost"])
            ts_host = f"{self.test_profile['tailscale']['serviceHost']}.{self.test_profile['tailscaleMagicDnsDomain']}"
            waited += self._pause_for_operator([
                f"1. Open https://{pocket_host}/signup/setup from an allowlisted operator IP.",
                "2. Create the rehearsal administrator account and enroll a test passkey.",
            ])
            run_cmd(
                [
                    sys.executable, str(SCRIPTS_DIR / "restore-pocket-id.py"),
                    "--profile", "recovery-test",
                    "--ref", self.state["ref"],
                    "--repository", self.state["repository"],
                    "--kubeconfig", self.state["kubeconfig_path"],
                    "--release-only", "--yes",
                ],
                capture=False,
            )
            waited += self._pause_for_operator([
                f"1. Open https://{pocket_host} and add the test user to 'argocd-admins'.",
                f"2. Confirm Argo CD SSO sign-in works at https://{ts_host}.",
            ])

        elif phase == "pre_loss_backup":
            self.state["pre_loss_backup"] = self._capture_and_verify_backup()

        elif phase == "simulate_loss":
            loc = check_rehearsal_availability(
                self.test_profile,
                explicit_location=self.state.get("location_override"),
                skip=bool(self.state.get("skip_availability_check")),
                prompt_fn=self.prompt_fn,
            )
            self.state["recovery_location_input"] = loc
            bucket = str(self.test_profile["tfStateBucket"])
            region = str(self.test_profile["awsRegion"])
            prefix = str(self.test_profile["parameterPrefix"])
            raw_cluster = s3_read_text(bucket, "cluster/terraform.tfstate", region)
            if not raw_cluster:
                raise RehearsalError("cluster/terraform.tfstate is missing; cannot locate rehearsal server.")
            info = extract_server_info(raw_cluster, str(self.test_profile["clusterName"]))
            token = read_ssm_rehearsal_secret(f"{prefix}/provisioning/hcloud-token", region, prefix)
            delete_verified_server(info, token)
            reason = wait_for_api_unreachable(info["kubeconfig"])
            print(f"Confirmed rehearsal Kubernetes API unreachable ({reason}).", flush=True)
            delete_verified_cluster_sidecars(raw_cluster, str(self.test_profile["clusterName"]), token)
            self.state["deleted_server"] = {k: info[k] for k in ("id", "name", "ipv4", "ipv6", "location")}
            self.state["t0_utc"] = format_utc(utc_now())
            print(f"RECOVERY CLOCK STARTED (T0 = {self.state['t0_utc']})", flush=True)

        elif phase == "reset_dead_cluster":
            if not self.state.get("t0_utc"):
                self.state["t0_utc"] = format_utc(utc_now())
            self._dispatch_rehearsal(
                "reset-dead-cluster",
                confirmation="reset-dead-cluster",
                recovery="verified",
            )

        elif phase == "recovery_deploy":
            loc_input = check_rehearsal_availability(
                self.test_profile,
                explicit_location=self.state.get("location_override"),
                skip=bool(self.state.get("skip_availability_check")),
                prompt_fn=self.prompt_fn,
            )
            self.state["recovery_location_input"] = loc_input
            self._dispatch_rehearsal("deploy", location=loc_input)
            run_cmd(
                [sys.executable, str(SCRIPTS_DIR / "cluster.py"), "fetch",
                 "--profile", "recovery-test", "--file", self.state["kubeconfig_path"]],
                capture=False,
            )
            raw_cluster = s3_read_text(str(self.test_profile["tfStateBucket"]), "cluster/terraform.tfstate", str(self.test_profile["awsRegion"]))
            if raw_cluster:
                self.state["recovery_location"] = extract_server_info(raw_cluster, str(self.test_profile["clusterName"]))["location"]

        elif phase == "restore_data":
            backup = self.state["pre_loss_backup"]
            local_path = Path(backup["local_path"])
            if not local_path.is_file() or pocket.sha256_file(local_path) != backup["sha256"]:
                raise RehearsalError(f"Pre-loss backup archive missing or hash mismatch: {local_path}")
            run_cmd(
                [
                    sys.executable, str(SCRIPTS_DIR / "restore-pocket-id.py"),
                    "--profile", "recovery-test",
                    "--ref", self.state["ref"],
                    "--repository", self.state["repository"],
                    "--kubeconfig", self.state["kubeconfig_path"],
                    "--identity", self.state["age_key_path"],
                    str(local_path),
                    "--keep-restricted", "--yes",
                ],
                capture=False,
            )

        elif phase == "verify_login_and_release":
            pocket_host = str(self.test_profile["pocketHost"])
            ts_host = f"{self.test_profile['tailscale']['serviceHost']}.{self.test_profile['tailscaleMagicDnsDomain']}"
            waited += self._pause_for_operator([
                f"1. Open https://{pocket_host} (while restricted to operator IP).",
                "2. Verify the pre-loss test passkey signs in cleanly.",
            ], count_in_recovery=True)
            run_cmd(
                [
                    sys.executable, str(SCRIPTS_DIR / "restore-pocket-id.py"),
                    "--profile", "recovery-test",
                    "--ref", self.state["ref"],
                    "--repository", self.state["repository"],
                    "--kubeconfig", self.state["kubeconfig_path"],
                    "--release-only", "--yes",
                ],
                capture=False,
            )
            waited += self._pause_for_operator([
                f"1. Verify test passkey sign-in on https://{pocket_host}.",
                f"2. Verify Argo CD SSO sign-in on https://{ts_host}.",
            ], count_in_recovery=True)

        elif phase == "post_recovery_verify_and_backup":
            pocket_host = str(self.test_profile["pocketHost"])
            probe_host = str(self.test_profile["probeHost"])
            wait_for_http(f"https://{pocket_host}/.well-known/openid-configuration", expected_status=200)
            wait_for_http(f"https://{probe_host}/", expected_status=200, expected_text="recovery-test-probe-ok")
            run_cmd([sys.executable, str(SCRIPTS_DIR / "cluster.py"), "check", "--profile", "recovery-test", "--file", self.state["kubeconfig_path"]], capture=False)
            self.state["post_recovery_backup"] = self._capture_and_verify_backup()
            self.state["t1_utc"] = format_utc(utc_now())
            print(f"RECOVERY CLOCK STOPPED (T1 = {self.state['t1_utc']})", flush=True)

        elif phase == "prod_isolation_diff":
            current = snapshot_production_baseline(self.prod_profile)
            diffs = diff_production_snapshots(self.state["prod_baseline"], current)
            if diffs:
                print("WARNING: Production snapshot differences detected:", file=sys.stderr)
                for item in diffs:
                    print(f"  - {item}", file=sys.stderr)
            else:
                print("Production S3 metadata, Pocket ID HTTPS, and DNS match baseline.", flush=True)
            pocket.banner(
                "OPERATOR ACTION REQUIRED",
                "Spot-check that production Cloudflare WAF rules and Tailscale svc:argocd backends are unchanged.",
            )
            t_wait = time.monotonic()
            answer = self.prompt_fn("Confirm production Cloudflare WAF and Tailscale svc:argocd are unchanged? [y/N]: ").strip().lower()
            waited += time.monotonic() - t_wait
            self.state["prod_diff"] = {
                "unchanged": not diffs,
                "changes": diffs,
                "manual_confirmed": answer in {"y", "yes"},
            }

        elif phase == "destroy_and_audit":
            self._dispatch_rehearsal("destroy", confirmation="destroy", recovery="verified")
            self.state["leftover_audit"] = audit_leftovers(self.test_profile, prompt_fn=self.prompt_fn)

        else:
            raise RehearsalError(f"Unknown phase: {phase}")

        ended = utc_now()
        self.state["phase_timings"][phase] = {
            "started_utc": format_utc(started),
            "ended_utc": format_utc(ended),
            "duration_s": round(time.monotonic() - t_start, 1),
            "operator_wait_s": round(waited, 1),
        }
        if phase not in self.state["completed_phases"]:
            self.state["completed_phases"].append(phase)
        self._save()

    def build_report(self) -> str:
        t0 = parse_utc(self.state["t0_utc"]) if self.state.get("t0_utc") else None
        t1 = parse_utc(self.state["t1_utc"]) if self.state.get("t1_utc") else None
        total_s = (t1 - t0).total_seconds() if (t0 and t1) else 0.0
        op_wait_s = float(self.state.get("operator_wait_recovery_s") or 0.0)
        auto_s = max(0.0, total_s - op_wait_s)
        audit = self.state.get("leftover_audit") or {}
        prod_diff = self.state.get("prod_diff") or {}
        pre_sha = (self.state.get("pre_loss_backup") or {}).get("sha256", "n/a")
        post_sha = (self.state.get("post_recovery_backup") or {}).get("sha256", "n/a")

        lines = [
            f"# Recovery Rehearsal Report ({self.state['run_id']})",
            "",
            f"- **Ref**: `{self.state['ref']}` (`{self.state['head_sha'][:12]}`)",
            f"- **Initial location**: `{self.state.get('initial_location', 'n/a')}`",
            f"- **Recovery location**: `{self.state.get('recovery_location', 'n/a')}`",
            f"- **T0 (UTC)**: `{self.state.get('t0_utc', 'n/a')}`",
            f"- **T1 (UTC)**: `{self.state.get('t1_utc', 'n/a')}`",
            f"- **Total T0→T1**: `{format_duration(total_s)}`",
            f"- **Automated recovery time**: `{format_duration(auto_s)}`",
            f"- **Operator wait time (during T0→T1)**: `{format_duration(op_wait_s)}`",
            f"- **Pre-loss backup SHA-256**: `{pre_sha}`",
            f"- **Post-recovery backup SHA-256**: `{post_sha}`",
            f"- **Production isolation unchanged**: `{prod_diff.get('unchanged')}`",
            f"- **Leftover audit**: `{json.dumps(audit)}`",
            "",
            "## Snippet for `docs/platform.md`",
            "",
            f"Latest sudden-loss **Recovery rehearsal** (`{self.state['run_id']}`, `{self.state['head_sha'][:7]}`, "
            f"location `{self.state.get('recovery_location', 'n/a')}`): "
            f"`T0`→`T1` total `{format_duration(total_s)}` "
            f"(`{format_duration(auto_s)}` automated, `{format_duration(op_wait_s)}` operator wait).",
        ]
        return "\n".join(lines) + "\n"

    def run(self) -> int:
        self._init_or_load_state()
        assert self.paths is not None
        if self.args.dry_run:
            pocket.banner(
                "RECOVERY REHEARSAL DRY RUN",
                f"Run ID:        {self.state['run_id']}",
                f"Repository:    {self.state['repository']}",
                f"Ref override:  {self.args.ref or '(current pushed branch)'}",
                f"age key:       {self.state['age_key_path']}",
                f"Runs dir:      {self.paths.run_dir}",
                f"Backups dir:   {self.state['backups_dir']}",
                f"Phases ({len(PHASES)}): " + " -> ".join(PHASES),
            )
            return 0

        completed = set(self.state.get("completed_phases", []))
        current_phase = ""
        try:
            for phase in PHASES:
                if phase in completed:
                    print(f"Skipping completed phase: {phase}", flush=True)
                    continue
                current_phase = phase
                self._run_phase(phase)
            report = self.build_report()
            self.paths.report_file.write_text(report, encoding="utf-8")
            pocket.set_restrictive_permissions(self.paths.report_file)
            print("\n" + report, flush=True)
            print(f"Saved report to {self.paths.report_file}", flush=True)
            return 0
        except (RehearsalError, pocket.MaintenanceError, ha.AvailabilityError, KeyboardInterrupt) as exc:
            self.state["last_error"] = f"{current_phase}: {exc}"
            self._save()
            print(f"\nREHEARSAL STOPPED during phase '{current_phase}': {exc}", file=sys.stderr)
            print("Environment left untouched. Resume with:", file=sys.stderr)
            print(f"  python scripts/run-recovery-test.py --resume {self.state['run_id']}", file=sys.stderr)
            print(
                "If abandoning, clean up with recovery-test.yml (action=destroy, confirmation=destroy, recovery=verified).",
                file=sys.stderr,
            )
            return 130 if isinstance(exc, KeyboardInterrupt) else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print the rehearsal plan without touching cloud resources.")
    parser.add_argument("--resume", metavar="RUN_ID", help="Resume a previous run from its checkpoint JSON.")
    parser.add_argument("--ref", help="Git branch or tag pushed on origin (default: current checked-out branch).")
    parser.add_argument("--repository", default=os.environ.get("REPOSITORY", pocket.DEFAULT_REPOSITORY))
    parser.add_argument("--age-key", type=Path, default=DEFAULT_AGE_KEY)
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument("--backups-dir", type=Path, default=DEFAULT_BACKUPS_DIR)
    parser.add_argument("--kubeconfig", type=Path, default=None)
    parser.add_argument("--location", choices=("auto", "nbg1", "fsn1", "hel1"), default=None)
    parser.add_argument("--skip-availability-check", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Skip the initial upfront confirmation prompt.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return RehearsalRunner(parse_args(argv)).run()


if __name__ == "__main__":
    raise SystemExit(main())
