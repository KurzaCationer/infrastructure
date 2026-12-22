"""Local operator helper for rotating ESO IAM keys, Cloudflare tokens, Tailscale OAuth, and manual SSM secrets.

Never prints secret values. Never runs in CI. Explicitly refuses to rotate the
Pocket ID database encryption key. Run with no arguments to list all targets.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import webbrowser

EXPECTED_ACCOUNT = "154009488279"
DEFAULT_REGION = "eu-central-1"
DEFAULT_REPO = "KurzaCationer/infrastructure"
ESO_USER = "kurza-infrastructure-eso-reader"
ESO_REVISION_VAR = "ESO_AWS_CREDENTIALS_REVISION"

NAME_PREFIX = "kurza-infra"
CF_API = "https://api.cloudflare.com/client/v4"
CF_ACCOUNT_TOKENS_URL = "https://dash.cloudflare.com/?to=/:account/api-tokens"
TS_API = "https://api.tailscale.com/api/v2"
TS_KEYS_URL = "https://login.tailscale.com/admin/settings/keys"

POCKET_HOST_PATH = Path(__file__).resolve().parents[1] / "argocd/charts/pocket-id/pocket-host.txt"
WAF_ENTRY_PATH = "/rulesets/phases/http_request_firewall_custom/entrypoint"

TAILSCALE_CLIENT_ID_PARAM = "/kurza-infrastructure/networking/tailscale-operator-client-id"
TAILSCALE_CLIENT_SECRET_PARAM = "/kurza-infrastructure/networking/tailscale-operator-client-secret"
TAILSCALE_SCOPES = ("services", "devices:core", "auth_keys")
TAILSCALE_TAGS = ("tag:kurza-k8s-operator",)

TARGET_ALIASES: dict[str, str] = {
    "tailscale-operator-client-secret": "tailscale-operator-oauth",
}

REFUSED_SECRETS = {"pocket-id-encryption-key"}


class CloudflareTarget(NamedTuple):
    param_name: str
    account_key: str
    account_label: str
    env_var: str
    permissions: tuple[str, ...]
    zones: tuple[str, ...]
    follow_up: str
    pocket_host_zone: bool = False
    external_secrets: tuple[tuple[str, str], ...] = ()
    restart_deployment: tuple[str, str] | None = None


CLOUDFLARE_TARGETS: dict[str, CloudflareTarget] = {
    "cf-waf-token": CloudflareTarget(
        param_name="/kurza-infrastructure/provisioning/cf-waf-token",
        account_key="cf-primary",
        account_label="primary Cloudflare account (kurza.nl / dylannas.nl)",
        env_var="CF_BOOTSTRAP_TOKEN",
        permissions=("Zone Read", "Zone WAF Write"),
        zones=(),
        pocket_host_zone=True,
        follow_up="Verify Pocket ID enrollment WAF actions (restrict/release/verify) before revoking the old token.",
    ),
    "cloudflare-external-dns-token": CloudflareTarget(
        param_name="/kurza-infrastructure/networking/cloudflare-external-dns-token",
        account_key="cf-primary",
        account_label="primary Cloudflare account (kurza.nl / dylannas.nl)",
        env_var="CF_BOOTSTRAP_TOKEN",
        permissions=("Zone Read", "DNS Write"),
        zones=("kurza.nl", "dylannas.nl"),
        external_secrets=(
            ("external-dns", "cloudflare-external-dns"),
            ("cert-manager", "cloudflare-external-dns"),
        ),
        restart_deployment=("external-dns", "external-dns"),
        follow_up=(
            "Force-sync ExternalSecrets in external-dns and cert-manager, restart deployment/external-dns, "
            "and verify DNS records and certificate renewal before revoking the old token."
        ),
    ),
    "cloudflare-external-dns-melanie-token": CloudflareTarget(
        param_name="/kurza-infrastructure/networking/cloudflare-external-dns-melanie-token",
        account_key="cf-melanie",
        account_label="Melanie Cloudflare account (melanievandegraaf.nl)",
        env_var="CF_MELANIE_BOOTSTRAP_TOKEN",
        permissions=("Zone Read", "DNS Write"),
        zones=("melanievandegraaf.nl",),
        external_secrets=(
            ("external-dns-melanie", "cloudflare-external-dns-melanie"),
            ("cert-manager", "cloudflare-external-dns-melanie"),
        ),
        restart_deployment=("external-dns-melanie", "external-dns-melanie"),
        follow_up=(
            "Force-sync ExternalSecrets in external-dns-melanie and cert-manager, restart deployment/external-dns-melanie, "
            "and verify DNS records and certificate renewal before revoking the old token."
        ),
    ),
}

# Kept for manual writes and backward compatibility (e.g. --manual or unit tests).
SSM_TARGETS: dict[str, tuple[str, str]] = {
    "hcloud-token": (
        "/kurza-infrastructure/provisioning/hcloud-token",
        "Verify on the next approved Deploy or image build before revoking the old Hetzner token.",
    ),
    **{name: (cfg.param_name, cfg.follow_up) for name, cfg in CLOUDFLARE_TARGETS.items()},
    "tailscale-operator-client-secret": (
        TAILSCALE_CLIENT_SECRET_PARAM,
        "Force-sync ExternalSecret tailscale/tailscale-operator-oauth, run "
        "`kubectl -n tailscale rollout restart deployment/operator`, and verify private Argo CD access "
        "before revoking the old OAuth client secret.",
    ),
}

ALL_KNOWN_TARGETS = (
    "eso-key",
    "cf-waf-token",
    "cloudflare-external-dns-token",
    "cloudflare-external-dns-melanie-token",
    "tailscale-operator-oauth",
    "hcloud-token",
    "pocket-id-encryption-key",
)

TARGET_TABLE: tuple[tuple[str, str, str], ...] = (
    (
        "eso-key",
        "auto (AWS IAM)",
        "GitHub Secrets ESO_AWS_ACCESS_KEY_ID / ESO_AWS_SECRET_ACCESS_KEY + var ESO_AWS_CREDENTIALS_REVISION",
    ),
    (
        "cf-waf-token",
        "auto (CF Account Token) / --manual",
        "/kurza-infrastructure/provisioning/cf-waf-token",
    ),
    (
        "cloudflare-external-dns-token",
        "auto (CF Account Token) / --manual",
        "/kurza-infrastructure/networking/cloudflare-external-dns-token",
    ),
    (
        "cloudflare-external-dns-melanie-token",
        "auto (CF Account Token, separate acct) / --manual",
        "/kurza-infrastructure/networking/cloudflare-external-dns-melanie-token",
    ),
    (
        "tailscale-operator-oauth",
        "auto (Tailscale OAuth) / --manual",
        f"{TAILSCALE_CLIENT_ID_PARAM} + client-secret (alias: tailscale-operator-client-secret)",
    ),
    (
        "hcloud-token",
        "manual only (no Hetzner token API)",
        "/kurza-infrastructure/provisioning/hcloud-token",
    ),
    (
        "pocket-id-encryption-key",
        "refused (DB lifetime)",
        "docs/pocket-id-encryption-key.md",
    ),
)


class BootstrapCache:
    """In-memory runtime-only cache of bootstrap admin tokens for a single CLI invocation."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}

    def get(
        self,
        key: str,
        *,
        env_var: str,
        label: str,
        console_url: str,
        instructions: str,
    ) -> str:
        if key in self._tokens:
            return self._tokens[key]
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            self._tokens[key] = env_val
            return env_val

        print(f"\nBootstrap authentication required for {label}.")
        print(f"  Env var (optional): {env_var}")
        print(f"  Required scope:     {instructions}")
        print(f"  Console URL:        {console_url}")
        if sys.stdin.isatty():
            reply = input("Open Console URL in your browser? [Y/n]: ").strip().lower()
            if reply in ("", "y", "yes"):
                webbrowser.open(console_url)
        value = getpass.getpass(f"Temporary bootstrap token for {label} (hidden, discarded on exit): ").strip()
        if not value:
            sys.exit(f"No bootstrap token provided for {label}.")
        self._tokens[key] = value
        return value


def print_targets() -> None:
    target_w = max(len("TARGET"), *(len(t[0]) for t in TARGET_TABLE))
    mode_w = max(len("MODE"), *(len(t[1]) for t in TARGET_TABLE))
    print("Rotatable credentials:")
    print(f"  {'TARGET':<{target_w}}  {'MODE':<{mode_w}}  DESTINATION")
    print(f"  {'-' * target_w}  {'-' * mode_w}  {'-' * 40}")
    for target, mode, dest in TARGET_TABLE:
        print(f"  {target:<{target_w}}  {mode:<{mode_w}}  {dest}")
    print("\nUsage:")
    print("  python3 scripts/rotate-secret.py <target> [<target> ...]")
    print("  python3 scripts/rotate-secret.py eso-key --prune <OLD_ACCESS_KEY_ID>")
    print("  python3 scripts/rotate-secret.py cf-waf-token --manual")
    print("  python3 scripts/rotate-secret.py cloudflare-external-dns-token --ttl-days 90")


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def managed_name(target: str, stamp: str | None = None) -> str:
    return f"{NAME_PREFIX}-{target}-{stamp or utc_timestamp()}"


def redact_secrets(text: str, secrets: tuple[str, ...]) -> str:
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[redacted]")
    return result


def prompt_yes_no(message: str, *, default: bool = False) -> bool:
    if not sys.stdin.isatty():
        return False
    suffix = " [Y/n]: " if default else " [y/N]: "
    reply = input(message + suffix).strip().lower()
    if not reply:
        return default
    return reply in ("y", "yes")


def require_account() -> None:
    raw = subprocess.check_output(["aws", "sts", "get-caller-identity", "--output", "json"], text=True)
    account = json.loads(raw).get("Account")
    if account != EXPECTED_ACCOUNT:
        sys.exit(f"Unexpected AWS account {account!r}; expected {EXPECTED_ACCOUNT}.")


def ssm_put_parameter(param_name: str, value: str, region: str) -> None:
    size = len(value.encode("utf-8"))
    if size < 1 or size > 4096:
        sys.exit(f"Invalid value length {size} bytes (SSM Standard tier requires 1..4096 bytes).")

    with tempfile.TemporaryDirectory() as tmp:
        payload = Path(tmp) / "put.json"
        payload.write_text(json.dumps({
            "Name": param_name,
            "Value": value,
            "Type": "SecureString",
            "Tier": "Standard",
            "Overwrite": True,
        }), encoding="utf-8")
        if os.name != "nt":
            os.chmod(payload, 0o600)
        try:
            proc = subprocess.run(
                ["aws", "ssm", "put-parameter", "--region", region, "--cli-input-json", f"file://{payload}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
        finally:
            if payload.exists():
                payload.unlink()
        if proc.returncode != 0:
            msg = redact_secrets(proc.stderr.strip(), (value,))
            sys.exit(f"aws ssm put-parameter failed for {param_name}: {msg}")
    print(f"Updated {param_name} ({size} bytes).")


def ssm_get_parameter(param_name: str, region: str) -> str | None:
    proc = subprocess.run(
        [
            "aws", "ssm", "get-parameter",
            "--region", region,
            "--name", param_name,
            "--with-decryption",
            "--query", "Parameter.Value",
            "--output", "text",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        if "ParameterNotFound" in proc.stderr:
            return None
        sys.exit(f"aws ssm get-parameter failed for {param_name}: {proc.stderr.strip()}")
    val = proc.stdout.strip()
    return val or None


def http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: Any = None,
    form_body: dict[str, str] | None = None,
    allow_statuses: tuple[int, ...] = (),
    redact: tuple[str, ...] = (),
) -> tuple[int, Any]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urlencode(form_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    request = Request(url, method=method, data=data, headers=req_headers)
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw.strip() else None)
    except HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace") if error.fp else ""
        if error.code in allow_statuses:
            try:
                parsed = json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                parsed = None
            return error.code, parsed
        detail = redact_secrets(raw.strip(), redact)
        raise SystemExit(f"HTTP {error.code} from {method} {url}: {detail}") from None
    except URLError as error:
        detail = redact_secrets(str(error.reason), redact)
        raise SystemExit(f"Network error calling {method} {url}: {detail}") from None


def cf_request(
    method: str,
    path: str,
    token: str,
    *,
    body: Any = None,
    allow_statuses: tuple[int, ...] = (),
) -> tuple[int, Any]:
    status, data = http_json(
        method,
        f"{CF_API}{path}",
        headers={"Authorization": f"Bearer {token}"},
        body=body,
        allow_statuses=allow_statuses,
        redact=(token,),
    )
    if status in allow_statuses and status >= 400:
        return status, data
    if not isinstance(data, dict) or not data.get("success", False):
        errors = redact_secrets(json.dumps(data.get("errors") if isinstance(data, dict) else data), (token,))
        raise SystemExit(f"Cloudflare API error on {method} {path}: {errors}")
    return status, data


def cf_paginated_get(path: str, token: str) -> list[dict[str, Any]]:
    sep = "&" if "?" in path else "?"
    page = 1
    items: list[dict[str, Any]] = []
    while True:
        _, data = cf_request("GET", f"{path}{sep}page={page}&per_page=100", token)
        batch = data.get("result") or []
        items.extend(batch)
        info = data.get("result_info") or {}
        total_pages = int(info.get("total_pages") or 1)
        if page >= total_pages or not batch:
            break
        page += 1
    return items


def read_pocket_host() -> str:
    host = POCKET_HOST_PATH.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
        sys.exit(f"Invalid Pocket ID host in {POCKET_HOST_PATH}.")
    return host


def cf_resolve_zone(zone_name: str, token: str) -> dict[str, Any]:
    _, data = cf_request("GET", f"/zones?name={zone_name}", token)
    matches = data.get("result") or []
    if len(matches) != 1:
        return {}
    zone = matches[0]
    zone_id = zone.get("id", "")
    account_id = (zone.get("account") or {}).get("id", "")
    if (
        zone.get("name") != zone_name
        or zone.get("status") != "active"
        or not re.fullmatch(r"[0-9a-f]{32}", zone_id)
        or not re.fullmatch(r"[0-9a-f]{32}", account_id)
    ):
        sys.exit(f"Unexpected or inactive Cloudflare zone metadata for {zone_name!r}.")
    return {"id": zone_id, "name": zone_name, "account_id": account_id}


def cf_resolve_target_zones(target: str, cfg: CloudflareTarget, token: str) -> tuple[str, list[dict[str, Any]]]:
    zones: list[dict[str, Any]] = []
    if cfg.pocket_host_zone:
        candidate = read_pocket_host()
        while "." in candidate:
            found = cf_resolve_zone(candidate, token)
            if found:
                zones.append(found)
                break
            candidate = candidate.split(".", 1)[1]
        if not zones:
            sys.exit(
                f"No active Cloudflare zone matching {read_pocket_host()} is visible to the bootstrap token for {target}."
            )
    else:
        for zname in cfg.zones:
            found = cf_resolve_zone(zname, token)
            if not found:
                sys.exit(
                    f"Zone {zname!r} is not visible to the supplied bootstrap token for {cfg.account_label}. "
                    "Check that you pasted the token for the right Cloudflare account."
                )
            zones.append(found)

    account_ids = {z["account_id"] for z in zones}
    if len(account_ids) != 1:
        sys.exit(
            f"Zones for {target} belong to multiple Cloudflare accounts ({sorted(account_ids)}); expected one."
        )
    return next(iter(account_ids)), zones


def cf_resolve_permission_groups(account_id: str, required: tuple[str, ...], token: str) -> list[dict[str, str]]:
    groups = cf_paginated_get(f"/accounts/{account_id}/tokens/permission_groups", token)
    resolved: list[dict[str, str]] = []
    for name in required:
        matches = [g for g in groups if str(g.get("name", "")).strip().lower() == name.lower()]
        if len(matches) > 1:
            zone_scoped = [
                g for g in matches if any("com.cloudflare.api.account.zone" in s for s in (g.get("scopes") or []))
            ]
            if len(zone_scoped) == 1:
                matches = zone_scoped
        if len(matches) != 1:
            sys.exit(
                f"Could not uniquely resolve Cloudflare permission group {name!r} "
                f"in account {account_id} (found {len(matches)} matches)."
            )
        resolved.append({"id": matches[0]["id"]})
    return resolved


def cf_verify_new_token(account_id: str, new_token: str, cfg: CloudflareTarget, zone_ids: list[str]) -> bool:
    _, data = cf_request("GET", f"/accounts/{account_id}/tokens/verify", new_token)
    status = (data.get("result") or {}).get("status")
    if status != "active":
        print(f"Cloudflare token verification returned unexpected status: {status!r}.")
        return False
    print("Cloudflare token verify check passed (status=active).")

    if cfg.pocket_host_zone:
        code, _ = cf_request(
            "GET",
            f"/zones/{zone_ids[0]}{WAF_ENTRY_PATH}",
            new_token,
            allow_statuses=(404,),
        )
        print(f"Cloudflare WAF ruleset read check passed (HTTP {code}).")
    return True


def _kubectl_json(args: list[str]) -> dict[str, Any]:
    raw = subprocess.check_output(["kubectl", *args, "-o", "json"], text=True)
    return json.loads(raw)


def _es_condition_ready(es: dict[str, Any]) -> tuple[bool, str | None]:
    status = es.get("status") or {}
    refresh_time = status.get("refreshTime")
    for cond in status.get("conditions") or []:
        if cond.get("type") == "Ready":
            ok = cond.get("status") == "True" and cond.get("reason") == "SecretSynced"
            return ok, refresh_time
    return False, refresh_time


def sync_and_verify_external_secrets(
    external_secrets: tuple[tuple[str, str], ...],
    restart_deployment: tuple[str, str] | None = None,
    *,
    timeout_seconds: int = 90,
) -> bool:
    try:
        previous_refresh: dict[tuple[str, str], str | None] = {}
        for ns, name in external_secrets:
            es = _kubectl_json(["-n", ns, "get", "externalsecret", name])
            _, prev = _es_condition_ready(es)
            previous_refresh[(ns, name)] = prev
            stamp = str(time.time_ns())
            subprocess.check_call(
                ["kubectl", "-n", ns, "annotate", "externalsecret", name, f"force-sync={stamp}", "--overwrite"],
                stdout=subprocess.DEVNULL,
            )

        deadline = time.monotonic() + timeout_seconds
        pending = set(external_secrets)
        while pending and time.monotonic() < deadline:
            for item in list(pending):
                ns, name = item
                es = _kubectl_json(["-n", ns, "get", "externalsecret", name])
                ready, refresh_time = _es_condition_ready(es)
                if ready and refresh_time and refresh_time != previous_refresh[item]:
                    print(f"ExternalSecret {ns}/{name} synced (refreshTime={refresh_time}).")
                    pending.remove(item)
            if pending:
                time.sleep(3)

        if pending:
            names = ", ".join(f"{ns}/{name}" for ns, name in sorted(pending))
            print(f"Timed out waiting for fresh SecretSynced on: {names}")
            return False

        if restart_deployment:
            ns, dep = restart_deployment
            subprocess.check_call(["kubectl", "-n", ns, "rollout", "restart", f"deployment/{dep}"])
            subprocess.check_call(["kubectl", "-n", ns, "rollout", "status", f"deployment/{dep}", "--timeout=120s"])
            print(f"Deployment {ns}/{dep} rolled out cleanly.")
        return True
    except FileNotFoundError:
        print("kubectl not found in PATH; skipping automated cluster verification.")
        return False
    except subprocess.CalledProcessError as exc:
        print(f"kubectl verification failed ({exc}); skipping automatic pruning.")
        return False


def verify_eso_cluster_health() -> bool:
    try:
        store = _kubectl_json(["get", "clustersecretstore", "aws-ssm"])
        store_ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in (store.get("status") or {}).get("conditions") or []
        )
        if not store_ready:
            print("ClusterSecretStore/aws-ssm is not Ready/Valid.")
            return False
        all_es = _kubectl_json(["get", "externalsecret", "-A"]).get("items") or []
        if len(all_es) < 6:
            print(f"Expected at least 6 ExternalSecrets; found {len(all_es)}.")
            return False
        not_synced = []
        for es in all_es:
            ok, _ = _es_condition_ready(es)
            if not ok:
                meta = es.get("metadata") or {}
                not_synced.append(f"{meta.get('namespace')}/{meta.get('name')}")
        if not_synced:
            print(f"ExternalSecrets not SecretSynced: {', '.join(not_synced)}")
            return False
        print(f"ClusterSecretStore/aws-ssm is Valid and all {len(all_es)} ExternalSecrets are SecretSynced.")
        return True
    except FileNotFoundError:
        print("kubectl not found in PATH; skipping automated cluster verification.")
        return False
    except subprocess.CalledProcessError as exc:
        print(f"kubectl check failed ({exc}).")
        return False


def _cf_prune_tokens(
    target: str,
    account_id: str,
    token: str,
    token_ids: list[dict[str, Any]],
) -> None:
    for item in token_ids:
        tid = item["id"]
        label = item.get("name", tid)
        if prompt_yes_no(f"Delete old Cloudflare token {label!r} ({tid})?"):
            cf_request("DELETE", f"/accounts/{account_id}/tokens/{tid}", token)
            print(f"Deleted old Cloudflare token {label!r} ({tid}).")
        else:
            print(f"Kept old token {tid}. Prune later with: python3 scripts/rotate-secret.py {target} --prune {tid}")


def rotate_cloudflare_target(
    target: str,
    region: str,
    cache: BootstrapCache,
    *,
    prune_old: str | None = None,
    ttl_days: int | None = None,
    no_verify: bool = False,
) -> None:
    cfg = CLOUDFLARE_TARGETS[target]
    bootstrap_token = cache.get(
        cfg.account_key,
        env_var=cfg.env_var,
        label=cfg.account_label,
        console_url=CF_ACCOUNT_TOKENS_URL,
        instructions="Account API Tokens: Write, Zone: Read (short TTL recommended)",
    )
    account_id, zones = cf_resolve_target_zones(target, cfg, bootstrap_token)
    zone_ids = [z["id"] for z in zones]
    zone_names = ", ".join(z["name"] for z in zones)

    if prune_old:
        _, existing = cf_request("GET", f"/accounts/{account_id}/tokens/{prune_old}", bootstrap_token)
        info = existing.get("result") or {}
        print(f"Found Cloudflare token {info.get('name', prune_old)!r} (status={info.get('status')}).")
        cf_request("DELETE", f"/accounts/{account_id}/tokens/{prune_old}", bootstrap_token)
        print(f"Deleted Cloudflare token {prune_old}.")
        return

    require_account()
    prefix = f"{NAME_PREFIX}-{target}-"
    existing_tokens = cf_paginated_get(f"/accounts/{account_id}/tokens", bootstrap_token)
    old_matches = [t for t in existing_tokens if str(t.get("name", "")).startswith(prefix)]

    perm_groups = cf_resolve_permission_groups(account_id, cfg.permissions, bootstrap_token)
    new_name = managed_name(target)
    payload: dict[str, Any] = {
        "name": new_name,
        "policies": [{
            "effect": "allow",
            "permission_groups": perm_groups,
            "resources": {f"com.cloudflare.api.account.zone.{zid}": "*" for zid in zone_ids},
        }],
    }
    if ttl_days is not None:
        if ttl_days < 1:
            sys.exit("--ttl-days must be a positive integer.")
        expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
        payload["expires_on"] = expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    _, created = cf_request("POST", f"/accounts/{account_id}/tokens", bootstrap_token, body=payload)
    result = created.get("result") or {}
    new_id = result.get("id")
    new_value = result.get("value")
    if not new_id or not new_value:
        sys.exit(f"Cloudflare API did not return token id/value when creating {new_name}.")

    ssm_put_parameter(cfg.param_name, new_value, region)
    print(f"Created Cloudflare Account API Token {new_name!r} (id={new_id}, zones={zone_names}).")

    if no_verify:
        print(f"Next step: {cfg.follow_up}")
        for old in old_matches:
            print(f"Prune later: python3 scripts/rotate-secret.py {target} --prune {old['id']}")
        return

    verified = cf_verify_new_token(account_id, new_value, cfg, zone_ids)
    if verified and cfg.external_secrets:
        verified = sync_and_verify_external_secrets(cfg.external_secrets, cfg.restart_deployment)
    elif verified and cfg.pocket_host_zone:
        print("Note: cf-waf-token is used by GitHub Actions Pocket ID enrollment workflows (not live pods).")

    if verified and old_matches:
        _cf_prune_tokens(target, account_id, bootstrap_token, old_matches)
    elif old_matches:
        print(f"Skipping automatic prune. Next step: {cfg.follow_up}")
        for old in old_matches:
            print(f"Prune later: python3 scripts/rotate-secret.py {target} --prune {old['id']}")
    else:
        print(f"No prior '{prefix}*' tokens found to prune. Remove any manually created old token in Cloudflare once verified.")


def ts_request(
    method: str,
    path: str,
    token: str,
    *,
    body: Any = None,
    allow_statuses: tuple[int, ...] = (),
) -> tuple[int, Any]:
    return http_json(
        method,
        f"{TS_API}{path}",
        headers={"Authorization": f"Bearer {token}"},
        body=body,
        allow_statuses=allow_statuses,
        redact=(token,),
    )


def ts_verify_oauth_client(client_id: str, client_secret: str) -> bool:
    _, data = http_json(
        "POST",
        f"{TS_API}/oauth/token",
        form_body={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
        redact=(client_secret,),
    )
    if not isinstance(data, dict) or not data.get("access_token"):
        print("Tailscale OAuth token exchange did not return an access_token.")
        return False
    print("Tailscale OAuth client credential exchange succeeded.")
    return True


def rotate_tailscale_oauth(
    region: str,
    cache: BootstrapCache,
    *,
    prune_old: str | None = None,
    no_verify: bool = False,
) -> None:
    admin_key = cache.get(
        "tailscale",
        env_var="TS_ADMIN_API_KEY",
        label="Tailscale admin API key",
        console_url=TS_KEYS_URL,
        instructions="Admin/Owner API access token able to create and delete OAuth clients",
    )
    require_account()
    current_client_id = ssm_get_parameter(TAILSCALE_CLIENT_ID_PARAM, region)

    if prune_old:
        if current_client_id and prune_old == current_client_id:
            sys.exit(
                f"Refusing to delete {prune_old}: it matches the active client ID in {TAILSCALE_CLIENT_ID_PARAM}."
            )
        ts_request("DELETE", f"/tailnet/-/keys/{prune_old}", admin_key)
        print(f"Deleted Tailscale OAuth client {prune_old}.")
        return

    prefix = f"{NAME_PREFIX}-tailscale-operator-oauth-"
    _, keys_data = ts_request("GET", "/tailnet/-/keys", admin_key)
    listed = (keys_data or {}).get("keys") or []
    old_ids: list[str] = []
    if current_client_id:
        old_ids.append(current_client_id)
    for key in listed:
        kid = key.get("id")
        if kid and str(key.get("description", "")).startswith(prefix) and kid not in old_ids:
            old_ids.append(kid)

    desc = managed_name("tailscale-operator-oauth")
    _, created = ts_request(
        "POST",
        "/tailnet/-/keys",
        admin_key,
        body={
            "keyType": "client",
            "description": desc,
            "scopes": list(TAILSCALE_SCOPES),
            "tags": list(TAILSCALE_TAGS),
        },
    )
    new_id = (created or {}).get("id")
    new_secret = (created or {}).get("key")
    if not new_id or not new_secret:
        sys.exit("Tailscale API did not return id/key when creating OAuth client.")

    ssm_put_parameter(TAILSCALE_CLIENT_ID_PARAM, new_id, region)
    try:
        ssm_put_parameter(TAILSCALE_CLIENT_SECRET_PARAM, new_secret, region)
    except SystemExit:
        print(
            f"WARNING: {TAILSCALE_CLIENT_ID_PARAM} was updated to {new_id}, "
            f"but updating {TAILSCALE_CLIENT_SECRET_PARAM} failed. Old client was NOT pruned."
        )
        raise
    print(f"Created Tailscale OAuth client {desc!r} (id={new_id}).")

    if no_verify:
        print(f"Next step: {SSM_TARGETS['tailscale-operator-client-secret'][1]}")
        for oid in old_ids:
            if oid != new_id:
                print(f"Prune later: python3 scripts/rotate-secret.py tailscale-operator-oauth --prune {oid}")
        return

    verified = ts_verify_oauth_client(new_id, new_secret)
    if verified:
        verified = sync_and_verify_external_secrets(
            (("tailscale", "tailscale-operator-oauth"),),
            ("tailscale", "operator"),
        )
    if verified and sys.stdin.isatty():
        verified = prompt_yes_no("Verify private Argo CD access works, then continue to prune old client(s)?")

    to_prune = [oid for oid in old_ids if oid != new_id]
    if verified and to_prune:
        for oid in to_prune:
            if prompt_yes_no(f"Delete old Tailscale OAuth client {oid}?"):
                ts_request("DELETE", f"/tailnet/-/keys/{oid}", admin_key)
                print(f"Deleted old Tailscale OAuth client {oid}.")
            else:
                print(
                    f"Kept old client {oid}. Prune later with: "
                    f"python3 scripts/rotate-secret.py tailscale-operator-oauth --prune {oid}"
                )
    elif to_prune:
        for oid in to_prune:
            print(f"Prune later: python3 scripts/rotate-secret.py tailscale-operator-oauth --prune {oid}")


def _prune_eso_key(keys: list[dict[str, Any]], prune_old: str) -> None:
    matching = [k for k in keys if k["AccessKeyId"] == prune_old]
    if not matching:
        sys.exit(f"Access key {prune_old} not found on {ESO_USER}.")
    if len(keys) < 2:
        sys.exit(f"Refusing to delete the only access key on {ESO_USER}.")
    subprocess.check_call(
        ["aws", "iam", "update-access-key", "--user-name", ESO_USER,
         "--access-key-id", prune_old, "--status", "Inactive"]
    )
    subprocess.check_call(
        ["aws", "iam", "delete-access-key", "--user-name", ESO_USER,
         "--access-key-id", prune_old]
    )
    print(f"Deactivated and deleted old key ending in ...{prune_old[-4:]}.")


def rotate_eso_key(repo: str, *, env_name: str = "production", prune_old: str | None = None, interactive: bool = False) -> None:
    require_account()
    keys = json.loads(subprocess.check_output(
        ["aws", "iam", "list-access-keys", "--user-name", ESO_USER, "--output", "json"],
        text=True,
    ))["AccessKeyMetadata"]

    if prune_old:
        _prune_eso_key(keys, prune_old)
        return

    if len(keys) >= 2:
        ids = ", ".join(k["AccessKeyId"] for k in keys)
        sys.exit(
            f"{ESO_USER} already has {len(keys)} access keys ({ids}). "
            "Verify the active key and pass `--prune <OLD_ACCESS_KEY_ID>` first."
        )

    old_ids = [k["AccessKeyId"] for k in keys]
    env_flags = ["--env", env_name] if env_name else []
    rev_raw = subprocess.run(
        ["gh", "variable", "get", ESO_REVISION_VAR, "--repo", repo, *env_flags, "--json", "value", "--jq", ".value"],
        capture_output=True, text=True, check=False,
    )
    current_rev = int(rev_raw.stdout.strip()) if rev_raw.returncode == 0 and rev_raw.stdout.strip().isdecimal() else 0
    next_rev = current_rev + 1

    created = json.loads(subprocess.check_output(
        ["aws", "iam", "create-access-key", "--user-name", ESO_USER, "--output", "json"],
        stderr=subprocess.DEVNULL,
        text=True,
    ))["AccessKey"]
    key_id = created["AccessKeyId"]
    secret_key = created["SecretAccessKey"]

    subprocess.run(
        ["gh", "secret", "set", "ESO_AWS_ACCESS_KEY_ID", "--repo", repo, *env_flags],
        input=key_id.encode("utf-8"), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["gh", "secret", "set", "ESO_AWS_SECRET_ACCESS_KEY", "--repo", repo, *env_flags],
        input=secret_key.encode("utf-8"), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["gh", "variable", "set", ESO_REVISION_VAR, "--repo", repo, *env_flags, "--body", str(next_rev)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    print(f"Created new key ending in ...{key_id[-4:]} and bumped {ESO_REVISION_VAR} to {next_rev}.")
    print("Next steps:")
    print("  1. Run the Deploy workflow manually on main so 02-bootstrap refreshes external-secrets/aws-ssm-auth.")
    print("  2. Confirm ClusterSecretStore/aws-ssm is Valid and all 6 ExternalSecrets are SecretSynced.")
    if old_ids:
        print(f"  3. Delete the old key with: python3 scripts/rotate-secret.py eso-key --prune {old_ids[0]}")

    if interactive and sys.stdin.isatty() and old_ids:
        if prompt_yes_no("Once Deploy finishes, run kubectl verification now?"):
            if verify_eso_cluster_health():
                refreshed = json.loads(subprocess.check_output(
                    ["aws", "iam", "list-access-keys", "--user-name", ESO_USER, "--output", "json"],
                    text=True,
                ))["AccessKeyMetadata"]
                for oid in old_ids:
                    if prompt_yes_no(f"Deactivate and delete old key ending in ...{oid[-4:]}?"):
                        _prune_eso_key(refreshed, oid)


def rotate_ssm_secret(target: str, region: str, *, from_stdin: bool = False) -> None:
    if target in REFUSED_SECRETS:
        sys.exit(
            f"Refusing to rotate {target}: the Pocket ID encryption key must match the database lifetime "
            "(see docs/pocket-id-encryption-key.md)."
        )
    if target not in SSM_TARGETS:
        sys.exit(f"Unknown secret target {target!r}. Choices: {', '.join(ALL_KNOWN_TARGETS)}")

    param_name, follow_up = SSM_TARGETS[target]
    require_account()
    raw_value = sys.stdin.read() if from_stdin else getpass.getpass(f"New value for {target} (hidden): ")
    value = raw_value.strip()
    ssm_put_parameter(param_name, value, region)
    print(f"Next step: {follow_up}")


def resolve_target(name: str) -> str:
    return TARGET_ALIASES.get(name, name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "targets",
        nargs="*",
        help="One or more targets to rotate (omit to list all targets)",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository owner/name")
    parser.add_argument("--env", default="production", help="GitHub Environment for ESO secrets/vars (default: production)")
    parser.add_argument("--region", default=DEFAULT_REGION, help="AWS region for SSM Parameter Store")
    parser.add_argument("--prune", metavar="ID", help="Prune a previously created old key/token/client ID (single target only)")
    parser.add_argument("--from-stdin", action="store_true", help="Read replacement manual SSM value from stdin (single target only)")
    parser.add_argument("--manual", action="store_true", help="Prompt/read a replacement value manually instead of generating via API")
    parser.add_argument("--ttl-days", type=int, help="Optional expiration in days for newly created Cloudflare Account API Tokens")
    parser.add_argument("--no-verify", action="store_true", help="Skip automated API/kubectl verification and interactive prune prompts")
    args = parser.parse_args(argv)

    if not args.targets:
        print_targets()
        return

    if len(args.targets) > 1:
        if args.prune:
            sys.exit("--prune can only be used with a single target.")
        if args.from_stdin:
            sys.exit("--from-stdin can only be used with a single target.")

    cache = BootstrapCache()
    for raw_target in args.targets:
        target = resolve_target(raw_target)
        if target in REFUSED_SECRETS:
            sys.exit(
                f"Refusing to rotate {target}: the Pocket ID encryption key must match the database lifetime "
                "(see docs/pocket-id-encryption-key.md)."
            )
        if target == "eso-key":
            if args.manual or args.from_stdin:
                sys.exit("--manual/--from-stdin are not valid with target 'eso-key'.")
            rotate_eso_key(args.repo, env_name=args.env, prune_old=args.prune, interactive=not args.no_verify)
        elif target in CLOUDFLARE_TARGETS:
            if args.manual or args.from_stdin:
                if args.prune:
                    sys.exit("--prune cannot be combined with --manual/--from-stdin.")
                rotate_ssm_secret(target, args.region, from_stdin=args.from_stdin)
            else:
                rotate_cloudflare_target(
                    target,
                    args.region,
                    cache,
                    prune_old=args.prune,
                    ttl_days=args.ttl_days,
                    no_verify=args.no_verify,
                )
        elif target == "tailscale-operator-oauth":
            if args.manual or args.from_stdin:
                if args.prune:
                    sys.exit("--prune cannot be combined with --manual/--from-stdin.")
                rotate_ssm_secret("tailscale-operator-client-secret", args.region, from_stdin=args.from_stdin)
            else:
                rotate_tailscale_oauth(
                    args.region,
                    cache,
                    prune_old=args.prune,
                    no_verify=args.no_verify,
                )
        elif target == "hcloud-token":
            if args.prune:
                sys.exit("--prune is not supported for manual-only target 'hcloud-token'.")
            rotate_ssm_secret(target, args.region, from_stdin=args.from_stdin)
        else:
            sys.exit(f"Unknown secret target {raw_target!r}. Run with no arguments to list valid targets.")


if __name__ == "__main__":
    main()
