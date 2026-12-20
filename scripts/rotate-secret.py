"""Local operator helper for rotating ESO IAM keys and manually rotated SSM secrets.

Never prints secret values. Never runs in CI. Explicitly refuses to rotate the
Pocket ID database encryption key.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

EXPECTED_ACCOUNT = "154009488279"
DEFAULT_REGION = "eu-central-1"
DEFAULT_REPO = "KurzaCationer/infrastructure"
ESO_USER = "kurza-infrastructure-eso-reader"
ESO_REVISION_VAR = "ESO_AWS_CREDENTIALS_REVISION"

SSM_TARGETS: dict[str, tuple[str, str]] = {
    "hcloud-token": (
        "/kurza-infrastructure/provisioning/hcloud-token",
        "Verify on the next approved Deploy or image build before revoking the old Hetzner token.",
    ),
    "cf-waf-token": (
        "/kurza-infrastructure/provisioning/cf-waf-token",
        "Verify Pocket ID enrollment WAF actions (restrict/release/verify) before revoking the old token.",
    ),
    "cloudflare-external-dns-token": (
        "/kurza-infrastructure/networking/cloudflare-external-dns-token",
        "Force-sync ExternalSecrets in external-dns and cert-manager, restart deployment/external-dns, "
        "and verify DNS records and certificate renewal before revoking the old token.",
    ),
    "cloudflare-external-dns-melanie-token": (
        "/kurza-infrastructure/networking/cloudflare-external-dns-melanie-token",
        "Force-sync ExternalSecrets in external-dns-melanie and cert-manager, restart deployment/external-dns-melanie, "
        "and verify DNS records and certificate renewal before revoking the old token.",
    ),
    "tailscale-operator-client-secret": (
        "/kurza-infrastructure/networking/tailscale-operator-client-secret",
        "Force-sync ExternalSecret tailscale/tailscale-operator-oauth, run "
        "`kubectl -n tailscale rollout restart deployment/operator`, and verify private Argo CD access "
        "before revoking the old OAuth client secret.",
    ),
}

REFUSED_SECRETS = {"pocket-id-encryption-key"}


def require_account() -> None:
    raw = subprocess.check_output(["aws", "sts", "get-caller-identity", "--output", "json"], text=True)
    account = json.loads(raw).get("Account")
    if account != EXPECTED_ACCOUNT:
        sys.exit(f"Unexpected AWS account {account!r}; expected {EXPECTED_ACCOUNT}.")


def rotate_eso_key(repo: str, *, prune_old: str | None = None) -> None:
    require_account()
    keys = json.loads(subprocess.check_output(
        ["aws", "iam", "list-access-keys", "--user-name", ESO_USER, "--output", "json"],
        text=True,
    ))["AccessKeyMetadata"]

    if prune_old:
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
        return

    if len(keys) >= 2:
        ids = ", ".join(k["AccessKeyId"] for k in keys)
        sys.exit(
            f"{ESO_USER} already has {len(keys)} access keys ({ids}). "
            "Verify the active key and pass `--prune <OLD_ACCESS_KEY_ID>` first."
        )

    old_ids = [k["AccessKeyId"] for k in keys]
    rev_raw = subprocess.run(
        ["gh", "variable", "get", ESO_REVISION_VAR, "--repo", repo, "--json", "value", "--jq", ".value"],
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
        ["gh", "secret", "set", "ESO_AWS_ACCESS_KEY_ID", "--repo", repo],
        input=key_id.encode("utf-8"), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["gh", "secret", "set", "ESO_AWS_SECRET_ACCESS_KEY", "--repo", repo],
        input=secret_key.encode("utf-8"), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["gh", "variable", "set", ESO_REVISION_VAR, "--repo", repo, "--body", str(next_rev)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    print(f"Created new key ending in ...{key_id[-4:]} and bumped {ESO_REVISION_VAR} to {next_rev}.")
    print("Next steps:")
    print("  1. Run the Deploy workflow manually on main so 02-bootstrap refreshes external-secrets/aws-ssm-auth.")
    print("  2. Confirm ClusterSecretStore/aws-ssm is Valid and all 6 ExternalSecrets are SecretSynced.")
    if old_ids:
        print(f"  3. Delete the old key with: python3 scripts/rotate-secret.py eso-key --prune {old_ids[0]}")


def rotate_ssm_secret(target: str, region: str, *, from_stdin: bool = False) -> None:
    if target in REFUSED_SECRETS:
        sys.exit(
            f"Refusing to rotate {target}: the Pocket ID encryption key must match the database lifetime "
            "(see docs/pocket-id-encryption-key.md)."
        )
    if target not in SSM_TARGETS:
        sys.exit(f"Unknown secret target {target!r}. Choices: eso-key, {', '.join(sorted(SSM_TARGETS))}")

    param_name, follow_up = SSM_TARGETS[target]
    require_account()
    raw_value = sys.stdin.read() if from_stdin else getpass.getpass(f"New value for {target} (hidden): ")
    value = raw_value.strip()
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
            msg = proc.stderr.strip().replace(value, "[redacted]")
            sys.exit(f"aws ssm put-parameter failed for {param_name}: {msg}")

    print(f"Updated {param_name} ({size} bytes).")
    print(f"Next step: {follow_up}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "target",
        help=f"eso-key, or one of: {', '.join(sorted(SSM_TARGETS))}",
    )
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository owner/name")
    parser.add_argument("--region", default=DEFAULT_REGION, help="AWS region for SSM Parameter Store")
    parser.add_argument("--prune", metavar="ACCESS_KEY_ID", help="For eso-key: deactivate and delete this old key")
    parser.add_argument("--from-stdin", action="store_true", help="Read replacement SSM value from stdin")
    args = parser.parse_args(argv)

    if args.target == "eso-key":
        rotate_eso_key(args.repo, prune_old=args.prune)
    else:
        if args.prune:
            sys.exit("--prune is only valid with target 'eso-key'.")
        rotate_ssm_secret(args.target, args.region, from_stdin=args.from_stdin)


if __name__ == "__main__":
    main()
