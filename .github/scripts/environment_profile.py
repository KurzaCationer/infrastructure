"""Load and validate environment profiles with fail-closed anti-production checks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Mapping


REPO_ROOT = Path(__file__).resolve().parents[2]
ENVIRONMENTS_DIR = REPO_ROOT / "environments"

ALLOWED_PAIRS = {
    "production": "production",
    "test-ephemeral": "recovery-test",
}

PROD_AWS_RESOURCE_NAMES = frozenset({
    "kurza-infrastructure-tf-state",
    "kurza-infrastructure-backups",
    "kurza-infrastructure-github-actions-role",
    "kurza-infrastructure-eso-reader",
    "kurza-infrastructure-backup-access",
    "kurza-infrastructure-ssm-ci-provisioning-read",
    "kurza-infrastructure-ssm-ci-identity-rw",
    "kurza-infrastructure-ssm-eso-read",
})

HOSTNAME_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
TS_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.ts\.net$")
ACCOUNT_ID_RE = re.compile(r"^\d{12}$")
IAM_ROLE_ARN_RE = re.compile(r"^arn:aws:iam::\d{12}:role/[A-Za-z0-9+=,.@_/:-]+$")
BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
TAG_RE = re.compile(r"^tag:[a-z0-9][a-z0-9-]*$")
SERVICE_RE = re.compile(r"^svc:[a-z0-9][a-z0-9-]*$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
PREFIX_RE = re.compile(r"^/[a-z0-9][a-z0-9-/]*[a-z0-9]$")

REQUIRED_TOP_KEYS = frozenset({
    "profile",
    "environment",
    "repoUrl",
    "targetRevision",
    "awsRegion",
    "awsAccountId",
    "awsIamRole",
    "tfStateBucket",
    "backupBucket",
    "tailscaleMagicDnsDomain",
    "pocketBackupAgeRecipient",
    "parameterPrefix",
    "clusterName",
    "defaultLocation",
    "allowedLocations",
    "serverType",
    "singleZone",
    "pocketHost",
    "probeHost",
    "acmeEmail",
    "wafRuleRef",
    "wafRuleDescription",
    "namespacePrefix",
    "enrollmentAnnotation",
    "accounts",
    "includeApps",
    "tailscale",
    "pocketId",
})

TAILSCALE_KEYS = (
    "operatorHostname",
    "operatorTag",
    "nodeTag",
    "proxyTag",
    "ingressTag",
    "ciTag",
    "proxyGroup",
    "ingressName",
    "serviceHost",
    "serviceName",
)

ACCOUNT_KEYS = ("parameterName", "tokenKey", "namespaceLabel", "dnsLabel", "txtOwnerId", "zones")
ZONE_KEYS = ("name", "apex", "wildcard")
POCKET_ID_KEYS = ("adminGroupName", "adminGroupFriendlyName", "oidcClientId", "oidcClientName")


class ProfileError(ValueError):
    """Raised when an environment profile is invalid or violates isolation guards."""


def _require_nonempty_str(obj: Mapping[str, object], key: str, context: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"{context}: '{key}' must be a non-empty string.")
    return value


def _domains_overlap(left: str, right: str) -> bool:
    left_norm = left.lower().rstrip(".")
    right_norm = right.lower().rstrip(".")
    return (
        left_norm == right_norm
        or left_norm.endswith(f".{right_norm}")
        or right_norm.endswith(f".{left_norm}")
    )


def _prefixes_overlap(left: str, right: str) -> bool:
    left_norm = left.rstrip("/") + "/"
    right_norm = right.rstrip("/") + "/"
    return left_norm.startswith(right_norm) or right_norm.startswith(left_norm)


def load_profile(profile: str, *, base_dir: Path | None = None) -> dict:
    """Load and structurally validate environments/<profile>.json."""
    if profile not in ALLOWED_PAIRS:
        raise ProfileError(f"Unsupported profile '{profile}'. Expected one of: {sorted(ALLOWED_PAIRS)}.")
    root = base_dir if base_dir is not None else ENVIRONMENTS_DIR
    path = root / f"{profile}.json"
    if not path.is_file():
        raise ProfileError(f"Missing environment profile file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProfileError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: root JSON value must be an object.")
    validate_profile_schema(data, expected_profile=profile)
    return data


def validate_profile_schema(data: Mapping[str, object], *, expected_profile: str | None = None) -> None:
    """Validate structure, field types, and single-zone invariants for a profile dict."""
    missing = sorted(REQUIRED_TOP_KEYS - set(data))
    extra = sorted(set(data) - REQUIRED_TOP_KEYS - {"$schema"})
    if missing:
        raise ProfileError(f"Profile missing required keys: {', '.join(missing)}.")
    if extra:
        raise ProfileError(f"Profile has unexpected keys: {', '.join(extra)}.")

    profile = _require_nonempty_str(data, "profile", "profile")
    environment = _require_nonempty_str(data, "environment", "profile")
    if expected_profile is not None and profile != expected_profile:
        raise ProfileError(f"Profile name '{profile}' does not match expected '{expected_profile}'.")
    validate_pair(profile, environment)

    repo_url = _require_nonempty_str(data, "repoUrl", profile)
    if not repo_url.startswith("https://github.com/"):
        raise ProfileError(f"{profile}: 'repoUrl' must start with https://github.com/.")

    target_revision = data["targetRevision"]
    if profile == "test-ephemeral":
        if target_revision is not None and not (isinstance(target_revision, str) and SHA40_RE.fullmatch(target_revision)):
            raise ProfileError(f"{profile}: 'targetRevision' must be null or a 40-char commit SHA.")
    elif not isinstance(target_revision, str) or not target_revision.strip():
        raise ProfileError(f"{profile}: 'targetRevision' must be a non-empty string.")

    _require_nonempty_str(data, "awsRegion", profile)
    account_id = _require_nonempty_str(data, "awsAccountId", profile)
    if not ACCOUNT_ID_RE.fullmatch(account_id):
        raise ProfileError(f"{profile}: 'awsAccountId' must be a 12-digit AWS account ID.")
    iam_role = _require_nonempty_str(data, "awsIamRole", profile)
    if not IAM_ROLE_ARN_RE.fullmatch(iam_role):
        raise ProfileError(f"{profile}: invalid 'awsIamRole' ARN: {iam_role}")
    tf_state_bucket = _require_nonempty_str(data, "tfStateBucket", profile)
    backup_bucket = _require_nonempty_str(data, "backupBucket", profile)
    for key, val in (("tfStateBucket", tf_state_bucket), ("backupBucket", backup_bucket)):
        if not BUCKET_RE.fullmatch(val):
            raise ProfileError(f"{profile}: invalid S3 bucket name for '{key}': {val}")
    if tf_state_bucket == backup_bucket:
        raise ProfileError(f"{profile}: 'tfStateBucket' and 'backupBucket' must be distinct.")
    ts_domain = _require_nonempty_str(data, "tailscaleMagicDnsDomain", profile)
    if not TS_DOMAIN_RE.fullmatch(ts_domain):
        raise ProfileError(f"{profile}: invalid 'tailscaleMagicDnsDomain': {ts_domain}")
    age_recipient = data["pocketBackupAgeRecipient"]
    if age_recipient is None:
        if profile == "production":
            raise ProfileError(f"{profile}: 'pocketBackupAgeRecipient' must be set for production.")
    elif not isinstance(age_recipient, str) or not age_recipient.startswith("age1"):
        raise ProfileError(f"{profile}: 'pocketBackupAgeRecipient' must be null or an age1... public key.")
    prefix = _require_nonempty_str(data, "parameterPrefix", profile)
    if not PREFIX_RE.fullmatch(prefix) or "//" in prefix:
        raise ProfileError(f"{profile}: invalid 'parameterPrefix' format: {prefix}")

    _require_nonempty_str(data, "clusterName", profile)
    default_location = _require_nonempty_str(data, "defaultLocation", profile)
    allowed_locations = data["allowedLocations"]
    if (
        not isinstance(allowed_locations, list)
        or not allowed_locations
        or not all(isinstance(loc, str) and loc.strip() for loc in allowed_locations)
    ):
        raise ProfileError(f"{profile}: 'allowedLocations' must be a non-empty list of strings.")
    if default_location not in allowed_locations:
        raise ProfileError(f"{profile}: 'defaultLocation' must be in 'allowedLocations'.")

    _require_nonempty_str(data, "serverType", profile)
    single_zone = data["singleZone"]
    if not isinstance(single_zone, bool):
        raise ProfileError(f"{profile}: 'singleZone' must be a boolean.")

    pocket_host = _require_nonempty_str(data, "pocketHost", profile)
    if not HOSTNAME_RE.fullmatch(pocket_host):
        raise ProfileError(f"{profile}: invalid 'pocketHost': {pocket_host}")

    probe_host = data["probeHost"]
    if probe_host is not None and (not isinstance(probe_host, str) or not HOSTNAME_RE.fullmatch(probe_host)):
        raise ProfileError(f"{profile}: 'probeHost' must be null or a valid hostname.")

    _require_nonempty_str(data, "acmeEmail", profile)
    _require_nonempty_str(data, "wafRuleRef", profile)
    _require_nonempty_str(data, "wafRuleDescription", profile)
    _require_nonempty_str(data, "namespacePrefix", profile)
    _require_nonempty_str(data, "enrollmentAnnotation", profile)

    accounts = data["accounts"]
    if not isinstance(accounts, dict) or not accounts:
        raise ProfileError(f"{profile}: 'accounts' must be a non-empty object.")

    all_zones: list[str] = []
    for account_name, account in accounts.items():
        if not isinstance(account_name, str) or not account_name or not isinstance(account, dict):
            raise ProfileError(f"{profile}: invalid account entry '{account_name}'.")
        missing_acct = [k for k in ACCOUNT_KEYS if k not in account]
        if missing_acct:
            raise ProfileError(f"{profile}.accounts.{account_name}: missing keys {missing_acct}.")
        param_name = _require_nonempty_str(account, "parameterName", f"{profile}.accounts.{account_name}")
        if not _prefixes_overlap(param_name, prefix) or not param_name.startswith(prefix.rstrip("/") + "/"):
            raise ProfileError(
                f"{profile}.accounts.{account_name}: parameterName must live under '{prefix}/'."
            )
        for key in ("tokenKey", "namespaceLabel", "dnsLabel", "txtOwnerId"):
            _require_nonempty_str(account, key, f"{profile}.accounts.{account_name}")
        zones = account["zones"]
        if not isinstance(zones, list) or not zones:
            raise ProfileError(f"{profile}.accounts.{account_name}: 'zones' must be a non-empty list.")
        for idx, zone in enumerate(zones):
            if not isinstance(zone, dict):
                raise ProfileError(f"{profile}.accounts.{account_name}.zones[{idx}]: must be an object.")
            for key in ZONE_KEYS:
                _require_nonempty_str(zone, key, f"{profile}.accounts.{account_name}.zones[{idx}]")
            zone_name = zone["name"]
            if not HOSTNAME_RE.fullmatch(zone_name):
                raise ProfileError(f"{profile}: invalid zone hostname '{zone_name}'.")
            all_zones.append(zone_name)

    if not any(_domains_overlap(pocket_host, z) for z in all_zones):
        raise ProfileError(f"{profile}: 'pocketHost' ({pocket_host}) must belong to a configured zone.")
    if probe_host is not None and not any(_domains_overlap(probe_host, z) for z in all_zones):
        raise ProfileError(f"{profile}: 'probeHost' ({probe_host}) must belong to a configured zone.")

    include_apps = data["includeApps"]
    if not isinstance(include_apps, list) or not all(isinstance(a, str) and a.strip() for a in include_apps):
        raise ProfileError(f"{profile}: 'includeApps' must be a list of non-empty strings.")

    if single_zone:
        if len(accounts) != 1 or len(all_zones) != 1:
            raise ProfileError(f"{profile}: singleZone profiles must define exactly 1 DNS account and 1 zone.")
        if include_apps:
            raise ProfileError(f"{profile}: singleZone profiles must keep 'includeApps' empty.")
        if probe_host is None:
            raise ProfileError(f"{profile}: singleZone profiles must define 'probeHost'.")

    tailscale = data["tailscale"]
    if not isinstance(tailscale, dict):
        raise ProfileError(f"{profile}: 'tailscale' must be an object.")
    for key in TAILSCALE_KEYS:
        val = _require_nonempty_str(tailscale, key, f"{profile}.tailscale")
        if key.endswith("Tag") and not TAG_RE.fullmatch(val):
            raise ProfileError(f"{profile}.tailscale.{key}: invalid tag '{val}'.")
        if key == "serviceName" and not SERVICE_RE.fullmatch(val):
            raise ProfileError(f"{profile}.tailscale.serviceName: invalid service '{val}'.")

    pocket_id = data["pocketId"]
    if not isinstance(pocket_id, dict):
        raise ProfileError(f"{profile}: 'pocketId' must be an object.")
    for key in POCKET_ID_KEYS:
        _require_nonempty_str(pocket_id, key, f"{profile}.pocketId")


def validate_pair(profile: str, environment: str) -> None:
    """Enforce the strict (profile, environment) allowlist."""
    expected_env = ALLOWED_PAIRS.get(profile)
    if expected_env is None:
        raise ProfileError(f"Unsupported profile '{profile}'. Expected one of: {sorted(ALLOWED_PAIRS)}.")
    if environment != expected_env:
        raise ProfileError(
            f"Profile/environment mismatch: '{profile}' requires environment '{expected_env}', got '{environment}'."
        )


def _collect_zones(profile_data: Mapping[str, object]) -> list[str]:
    zones: list[str] = []
    accounts = profile_data["accounts"]
    assert isinstance(accounts, dict)
    for account in accounts.values():
        for zone in account["zones"]:
            zones.append(zone["name"])
    return zones


def validate_test_ephemeral_safety(
    candidate: Mapping[str, object],
    *,
    production: Mapping[str, object] | None = None,
    env_vars: Mapping[str, str] | None = None,
) -> None:
    """Fail closed if a test-ephemeral profile or its runtime env vars collide with production."""
    validate_profile_schema(candidate, expected_profile="test-ephemeral")
    prod = production if production is not None else load_profile("production")

    collisions: list[str] = []

    prod_zones = _collect_zones(prod)
    cand_zones = _collect_zones(candidate)
    for cand_zone in cand_zones:
        for prod_zone in prod_zones:
            if _domains_overlap(cand_zone, prod_zone):
                collisions.append(f"zone '{cand_zone}' overlaps production zone '{prod_zone}'")

    for host_key in ("pocketHost", "probeHost"):
        host = candidate[host_key]
        if isinstance(host, str):
            for prod_zone in prod_zones:
                if _domains_overlap(host, prod_zone):
                    collisions.append(f"{host_key} '{host}' overlaps production zone '{prod_zone}'")

    if candidate["clusterName"] == prod["clusterName"]:
        collisions.append(f"clusterName '{candidate['clusterName']}' matches production")

    if _prefixes_overlap(str(candidate["parameterPrefix"]), str(prod["parameterPrefix"])):
        collisions.append(
            f"parameterPrefix '{candidate['parameterPrefix']}' overlaps production '{prod['parameterPrefix']}'"
        )

    for key in ("tfStateBucket", "backupBucket", "awsIamRole"):
        if candidate[key] == prod[key]:
            collisions.append(f"{key} '{candidate[key]}' matches production")
    if candidate["tfStateBucket"] in PROD_AWS_RESOURCE_NAMES:
        collisions.append(f"tfStateBucket references production bucket '{candidate['tfStateBucket']}'")
    if candidate["backupBucket"] in PROD_AWS_RESOURCE_NAMES:
        collisions.append(f"backupBucket references production bucket '{candidate['backupBucket']}'")
    for prod_name in PROD_AWS_RESOURCE_NAMES:
        if str(candidate["awsIamRole"]).endswith(f"/{prod_name}"):
            collisions.append(f"awsIamRole references production role '{prod_name}'")
    if (
        candidate["pocketBackupAgeRecipient"] is not None
        and candidate["pocketBackupAgeRecipient"] == prod["pocketBackupAgeRecipient"]
    ):
        collisions.append("pocketBackupAgeRecipient matches production")

    for key in ("wafRuleRef", "namespacePrefix", "enrollmentAnnotation"):
        if candidate[key] == prod[key]:
            collisions.append(f"{key} '{candidate[key]}' matches production")

    prod_accts = prod["accounts"]
    cand_accts = candidate["accounts"]
    assert isinstance(prod_accts, dict) and isinstance(cand_accts, dict)
    prod_txt_owners = {a["txtOwnerId"] for a in prod_accts.values()}
    prod_params = {a["parameterName"] for a in prod_accts.values()}
    prod_labels = {a["namespaceLabel"] for a in prod_accts.values()} | {a["dnsLabel"] for a in prod_accts.values()}
    for acct_name, acct in cand_accts.items():
        if acct["txtOwnerId"] in prod_txt_owners:
            collisions.append(f"accounts.{acct_name}.txtOwnerId '{acct['txtOwnerId']}' matches production")
        if acct["parameterName"] in prod_params:
            collisions.append(f"accounts.{acct_name}.parameterName '{acct['parameterName']}' matches production")
        for label_key in ("namespaceLabel", "dnsLabel"):
            if acct[label_key] in prod_labels:
                collisions.append(f"accounts.{acct_name}.{label_key} '{acct[label_key]}' matches production")

    prod_ts = prod["tailscale"]
    cand_ts = candidate["tailscale"]
    assert isinstance(prod_ts, dict) and isinstance(cand_ts, dict)
    for key in TAILSCALE_KEYS:
        if cand_ts[key] == prod_ts[key]:
            collisions.append(f"tailscale.{key} '{cand_ts[key]}' matches production")

    if env_vars is not None:
        for var_name in ("TF_STATE_BUCKET", "BACKUP_BUCKET", "AWS_IAM_ROLE", "TS_MAGICDNS_DOMAIN", "POCKET_BACKUP_AGE_RECIPIENT"):
            val = env_vars.get(var_name, "").strip()
            if not val:
                continue
            if var_name in ("TF_STATE_BUCKET", "BACKUP_BUCKET") and val in PROD_AWS_RESOURCE_NAMES:
                collisions.append(f"env {var_name} references production bucket '{val}'")
            if var_name == "AWS_IAM_ROLE":
                for prod_name in PROD_AWS_RESOURCE_NAMES:
                    if val.endswith(f"/{prod_name}") or val == prod_name:
                        collisions.append(f"env AWS_IAM_ROLE references production role '{prod_name}'")
            if var_name == "TS_MAGICDNS_DOMAIN":
                for prod_zone in prod_zones:
                    if _domains_overlap(val, prod_zone):
                        collisions.append(f"env TS_MAGICDNS_DOMAIN overlaps production zone '{prod_zone}'")
        state_bucket = env_vars.get("TF_STATE_BUCKET", "").strip()
        backup_bucket = env_vars.get("BACKUP_BUCKET", "").strip()
        if state_bucket and backup_bucket and state_bucket == backup_bucket:
            collisions.append("env TF_STATE_BUCKET and BACKUP_BUCKET must be distinct buckets")

    if collisions:
        raise ProfileError("test-ephemeral isolation check failed: " + "; ".join(collisions))


def require_ci_apply_authorization(
    profile: str,
    environment: str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Authorize a mutating operation for the given (profile, environment) pair."""
    validate_pair(profile, environment)
    runtime_env = env if env is not None else os.environ
    data = load_profile(profile)
    if profile == "test-ephemeral":
        if runtime_env.get("GITHUB_ACTIONS") != "true" or runtime_env.get("REHEARSAL_ENV") != "recovery-test":
            raise ProfileError(
                "Applying 'test-ephemeral' is restricted to GitHub Actions environment 'recovery-test' "
                "(requires GITHUB_ACTIONS=true and REHEARSAL_ENV=recovery-test)."
            )
        validate_test_ephemeral_safety(data, env_vars=runtime_env)
    return data


def format_github_env(
    data: Mapping[str, object],
    *,
    revision: str | None = None,
) -> dict[str, str]:
    """Build non-secret environment variables derived from an environment profile."""
    tailscale = data["tailscale"]
    assert isinstance(tailscale, dict)
    env_out = {
        "AWS_REGION": str(data["awsRegion"]),
        "TF_VAR_aws_region": str(data["awsRegion"]),
        "AWS_ACCOUNT_ID": str(data["awsAccountId"]),
        "AWS_IAM_ROLE": str(data["awsIamRole"]),
        "TF_STATE_BUCKET": str(data["tfStateBucket"]),
        "TF_VAR_state_bucket": str(data["tfStateBucket"]),
        "BACKUP_BUCKET": str(data["backupBucket"]),
        "TF_VAR_tailscale_magicdns_domain": str(data["tailscaleMagicDnsDomain"]),
        "SSM_PARAMETER_PREFIX": str(data["parameterPrefix"]),
        "TS_NODE_TAG": str(tailscale["nodeTag"]),
        "TS_PROXY_GROUP_NAME": str(tailscale["proxyGroup"]),
        "TS_INGRESS_NAME": str(tailscale["ingressName"]),
        "POCKET_HOST": str(data["pocketHost"]),
        "WAF_RULE_REF": str(data["wafRuleRef"]),
        "WAF_RULE_DESCRIPTION": str(data["wafRuleDescription"]),
        "ENROLLMENT_ANNOTATION": str(data["enrollmentAnnotation"]),
    }
    if data["pocketBackupAgeRecipient"] is not None:
        env_out["POCKET_BACKUP_AGE_RECIPIENT"] = str(data["pocketBackupAgeRecipient"])
    if data["profile"] == "test-ephemeral" and revision:
        env_out["TF_VAR_target_revision"] = revision
    return env_out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate environment profile and isolation guards.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate profile schema and (for test-ephemeral) anti-prod guards.")
    p_val.add_argument("--profile", required=True, choices=sorted(ALLOWED_PAIRS))
    p_val.add_argument("--environment", required=True)
    p_val.add_argument("--check-env", action="store_true", help="Also check runtime env vars for production collisions.")

    p_auth = sub.add_parser("authorize-apply", help="Require CI authorization for applying a profile.")
    p_auth.add_argument("--profile", required=True, choices=sorted(ALLOWED_PAIRS))
    p_auth.add_argument("--environment", required=True)

    p_env = sub.add_parser("github-env", help="Validate/authorize profile and export non-secret values to GITHUB_ENV.")
    p_env.add_argument("--profile", required=True, choices=sorted(ALLOWED_PAIRS))
    p_env.add_argument("--environment", required=True)
    p_env.add_argument("--expected-ci-tag", default="")
    p_env.add_argument("--revision", default="")
    p_env.add_argument("--require-apply-auth", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "validate":
            validate_pair(args.profile, args.environment)
            data = load_profile(args.profile)
            if args.profile == "test-ephemeral":
                validate_test_ephemeral_safety(data, env_vars=os.environ if args.check_env else None)
            print(f"OK: profile={args.profile} environment={args.environment}")
            return 0
        if args.command == "authorize-apply":
            require_ci_apply_authorization(args.profile, args.environment)
            print(f"AUTHORIZED: profile={args.profile} environment={args.environment}")
            return 0
        if args.command == "github-env":
            if args.require_apply_auth:
                data = require_ci_apply_authorization(args.profile, args.environment)
            else:
                validate_pair(args.profile, args.environment)
                data = load_profile(args.profile)
                if args.profile == "test-ephemeral":
                    validate_test_ephemeral_safety(data, env_vars=os.environ)
            if args.expected_ci_tag and data["tailscale"]["ciTag"] != args.expected_ci_tag:
                raise ProfileError("ci_tag input does not match profile tailscale.ciTag")
            entries = format_github_env(data, revision=args.revision or None)
            github_env = os.environ.get("GITHUB_ENV")
            if github_env:
                with open(github_env, "a", encoding="utf-8") as handle:
                    for key, value in entries.items():
                        handle.write(f"{key}={value}\n")
            else:
                for key, value in entries.items():
                    print(f"{key}={value}")
            return 0
        raise ProfileError(f"Unknown command: {args.command}")
    except ProfileError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
