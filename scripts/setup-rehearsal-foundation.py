"""Idempotent local helper to prepare the isolated recovery-test Foundation layer.

Scope is strictly limited to `terraform/layers/00-foundation` (using the test
state bucket and standard `foundation/terraform.tfstate` key), out-of-band
`eso-reader` access key creation, offline `age` key generation, and populating
the `recovery-test` GitHub Environment. It never touches `01-cluster`,
`02-bootstrap`, or `03-identity`, and never prints secrets or private keys.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / ".github" / "scripts"))
import environment_profile as ep  # noqa: E402

FOUNDATION_DIR = REPO_ROOT / "terraform" / "layers" / "00-foundation"
DEFAULT_REPO = "KurzaCationer/infrastructure"
DEFAULT_ENVIRONMENT = "recovery-test"
DEFAULT_AGE_KEY_PATH = Path.home() / "pocket-id-backups" / "recovery-test.agekey"
DEFAULT_TF_DATA_DIR = Path.home() / ".terraform-data" / "recovery-test-foundation"
ALLOWED_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")


class SetupError(RuntimeError):
    """Raised when recovery-test foundation validation or setup fails."""


def build_foundation_config(
    *,
    state_bucket: str,
    backup_bucket: str,
    account_id: str,
    github_actions_role_name: str,
    eso_reader_user_name: str,
    aws_region: str | None = None,
    parameter_prefix: str | None = None,
) -> dict[str, str]:
    """Build and fail-closed validate 00-foundation variables against production."""
    profile = ep.load_profile("recovery-test")
    region = aws_region or profile["awsRegion"]
    prefix = parameter_prefix or profile["parameterPrefix"]
    for label, bucket in (("state_bucket", state_bucket), ("backup_bucket", backup_bucket)):
        if not ALLOWED_BUCKET_RE.fullmatch(bucket):
            raise SetupError(f"Invalid S3 bucket name for {label}: {bucket}")
    if not re.fullmatch(r"\d{12}", account_id):
        raise SetupError("account_id must be a 12-digit AWS account ID.")

    ep.validate_recovery_test_safety(
        profile,
        env_vars={
            "TF_STATE_BUCKET": state_bucket,
            "BACKUP_BUCKET": backup_bucket,
            "AWS_IAM_ROLE": f"arn:aws:iam::{account_id}:role/{github_actions_role_name}",
        },
    )
    if github_actions_role_name in ep.PROD_AWS_RESOURCE_NAMES:
        raise SetupError(f"Refusing production IAM role name: {github_actions_role_name}")
    if eso_reader_user_name in ep.PROD_AWS_RESOURCE_NAMES:
        raise SetupError(f"Refusing production ESO reader user name: {eso_reader_user_name}")
    if prefix.rstrip("/") == "/kurza-infrastructure" or prefix.startswith("/kurza-infrastructure/"):
        raise SetupError(f"Refusing production SSM prefix: {prefix}")

    return {
        "aws_region": region,
        "account_id": account_id,
        "state_bucket_name": state_bucket,
        "backup_bucket_name": backup_bucket,
        "github_actions_role_name": github_actions_role_name,
        "eso_reader_user_name": eso_reader_user_name,
        "parameter_prefix": prefix,
        "name_prefix": prefix.lstrip("/"),
    }


def _run(
    cmd: list[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        check=check,
        env=env,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def ensure_state_bucket(bucket: str, region: str) -> None:
    """Ensure the isolated test state bucket exists with versioning, encryption, and public access blocks."""
    probe = _run(["aws", "s3api", "head-bucket", "--bucket", bucket], check=False, capture=True)
    if probe.returncode != 0:
        cmd = ["aws", "s3api", "create-bucket", "--bucket", bucket, "--region", region]
        if region != "us-east-1":
            cmd.extend(["--create-bucket-configuration", f"LocationConstraint={region}"])
        _run(cmd)
    _run([
        "aws", "s3api", "put-bucket-versioning", "--bucket", bucket,
        "--versioning-configuration", "Status=Enabled",
    ])
    _run([
        "aws", "s3api", "put-bucket-encryption", "--bucket", bucket,
        "--server-side-encryption-configuration",
        json.dumps({"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}),
    ])
    _run([
        "aws", "s3api", "put-public-access-block", "--bucket", bucket,
        "--public-access-block-configuration",
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true",
    ])


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _parse_policy_document(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        return json.loads(unquote(raw))
    return {}


def resolve_expected_oidc_sub(
    repo: str = DEFAULT_REPO,
    environment: str = DEFAULT_ENVIRONMENT,
) -> str:
    """Resolve the exact GitHub OIDC `sub` claim for `repo` + `environment`.

    Queries GitHub's repository OIDC customization endpoint so immutable subject
    formats (e.g. `repo:Owner@<id>/repo@<id>:environment:<env>`) are detected
    before CI runs. Falls back to `repo:<repo>:environment:<env>` if unavailable.
    """
    default_sub = f"repo:{repo}:environment:{environment}"
    probe = _run(
        ["gh", "api", f"repos/{repo}/actions/oidc/customization/sub"],
        check=False,
        capture=True,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return default_sub
    try:
        data = json.loads(probe.stdout)
    except json.JSONDecodeError:
        return default_sub
    prefix = data.get("sub_claim_prefix")
    if isinstance(prefix, str) and prefix.strip():
        return f"{prefix.strip()}:environment:{environment}"
    return default_sub


def _condition_allows_value(condition: dict[str, Any], claim_key: str, expected: str) -> bool:
    for op, matcher in (("StringEquals", lambda pat, val: pat == val), ("StringLike", lambda pat, val: fnmatch.fnmatchcase(val, pat))):
        block = condition.get(op)
        if not isinstance(block, dict):
            continue
        for candidate in _as_list(block.get(claim_key)):
            if isinstance(candidate, str) and matcher(candidate, expected):
                return True
    return False


def _extract_trust_subjects(document: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for stmt in _as_list(document.get("Statement")):
        if not isinstance(stmt, dict) or stmt.get("Effect") != "Allow":
            continue
        cond = stmt.get("Condition")
        if not isinstance(cond, dict):
            continue
        for op in ("StringEquals", "StringLike"):
            block = cond.get(op)
            if isinstance(block, dict):
                for val in _as_list(block.get("token.actions.githubusercontent.com:sub")):
                    if isinstance(val, str):
                        found.append(val)
    return found


def _validate_oidc_trust_policy(
    document: dict[str, Any],
    *,
    role_name: str,
    expected_sub: str,
) -> list[str]:
    errors: list[str] = []
    oidc_statements: list[dict[str, Any]] = []
    for stmt in _as_list(document.get("Statement")):
        if not isinstance(stmt, dict) or stmt.get("Effect") != "Allow":
            continue
        actions = [str(a) for a in _as_list(stmt.get("Action"))]
        if not any(fnmatch.fnmatchcase("sts:AssumeRoleWithWebIdentity", pat) for pat in actions):
            continue
        principal = stmt.get("Principal")
        federated = _as_list(principal.get("Federated")) if isinstance(principal, dict) else []
        if any("token.actions.githubusercontent.com" in str(p) for p in federated):
            oidc_statements.append(stmt)

    if not oidc_statements:
        errors.append(
            f"IAM role '{role_name}' trust policy does not allow sts:AssumeRoleWithWebIdentity "
            "from GitHub's OIDC provider (token.actions.githubusercontent.com)."
        )
        return errors

    aud_ok = any(
        isinstance(stmt.get("Condition"), dict)
        and _condition_allows_value(stmt["Condition"], "token.actions.githubusercontent.com:aud", "sts.amazonaws.com")
        for stmt in oidc_statements
    )
    if not aud_ok:
        errors.append(
            f"IAM role '{role_name}' trust policy does not allow audience 'sts.amazonaws.com' "
            "(token.actions.githubusercontent.com:aud)."
        )

    sub_ok = any(
        isinstance(stmt.get("Condition"), dict)
        and _condition_allows_value(stmt["Condition"], "token.actions.githubusercontent.com:sub", expected_sub)
        for stmt in oidc_statements
    )
    if not sub_ok:
        configured = _extract_trust_subjects(document)
        found_desc = ", ".join(repr(s) for s in configured) if configured else "(none)"
        errors.append(
            f"IAM role '{role_name}' OIDC trust policy subject does not match expected '{expected_sub}' "
            f"(found: {found_desc}). Update the role trust policy so GitHub Actions OIDC can assume it."
        )
    return errors


def _statement_allows(stmt: dict[str, Any], action: str, resource: str) -> bool:
    if stmt.get("Effect") != "Allow":
        return False
    actions = [str(a).lower() for a in _as_list(stmt.get("Action"))]
    if not any(fnmatch.fnmatchcase(action.lower(), pat) for pat in actions):
        return False
    resources = [str(r) for r in _as_list(stmt.get("Resource"))]
    return any(fnmatch.fnmatchcase(resource, pat) for pat in resources)


def _validate_state_bucket_policies(
    documents: list[dict[str, Any]],
    *,
    role_name: str,
    state_bucket: str,
) -> list[str]:
    statements = [
        stmt
        for doc in documents
        for stmt in _as_list(doc.get("Statement"))
        if isinstance(stmt, dict)
    ]
    bucket_arn = f"arn:aws:s3:::{state_bucket}"
    required_checks = (
        ("s3:ListBucket", bucket_arn, f"s3:ListBucket on {bucket_arn}"),
        ("s3:GetBucketVersioning", bucket_arn, f"s3:GetBucketVersioning on {bucket_arn}"),
        ("s3:GetObject", f"{bucket_arn}/cluster/terraform.tfstate", f"s3:GetObject on {state_bucket}/cluster/terraform.tfstate"),
        ("s3:PutObject", f"{bucket_arn}/cluster/terraform.tfstate", f"s3:PutObject on {state_bucket}/cluster/terraform.tfstate"),
        ("s3:GetObject", f"{bucket_arn}/bootstrap/terraform.tfstate", f"s3:GetObject on {state_bucket}/bootstrap/terraform.tfstate"),
        ("s3:PutObject", f"{bucket_arn}/bootstrap/terraform.tfstate", f"s3:PutObject on {state_bucket}/bootstrap/terraform.tfstate"),
        ("s3:GetObject", f"{bucket_arn}/identity/terraform.tfstate", f"s3:GetObject on {state_bucket}/identity/terraform.tfstate"),
        ("s3:PutObject", f"{bucket_arn}/identity/terraform.tfstate", f"s3:PutObject on {state_bucket}/identity/terraform.tfstate"),
        ("s3:GetObject", f"{bucket_arn}/cluster/deployment-status", f"s3:GetObject on {state_bucket}/cluster/deployment-status"),
        ("s3:PutObject", f"{bucket_arn}/cluster/deployment-status", f"s3:PutObject on {state_bucket}/cluster/deployment-status"),
        ("s3:DeleteObject", f"{bucket_arn}/cluster/terraform.tfstate.tflock", f"s3:DeleteObject on {state_bucket}/cluster/terraform.tfstate.tflock"),
        ("s3:DeleteObject", f"{bucket_arn}/bootstrap/terraform.tfstate.tflock", f"s3:DeleteObject on {state_bucket}/bootstrap/terraform.tfstate.tflock"),
        ("s3:DeleteObject", f"{bucket_arn}/identity/terraform.tfstate.tflock", f"s3:DeleteObject on {state_bucket}/identity/terraform.tfstate.tflock"),
        ("s3:GetObject", f"{bucket_arn}/archive/probe", f"s3:GetObject on {state_bucket}/archive/*"),
        ("s3:PutObject", f"{bucket_arn}/archive/probe", f"s3:PutObject on {state_bucket}/archive/*"),
    )
    missing = [
        label
        for action, resource, label in required_checks
        if not any(_statement_allows(stmt, action, resource) for stmt in statements)
    ]
    if not missing:
        return []
    return [
        f"IAM role '{role_name}' is missing required Terraform state-bucket permissions for '{state_bucket}' "
        f"(attach/update the tf-state-access policy per docs/setup.md): " + "; ".join(missing)
    ]


def _load_role_policy_documents(role_name: str) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []

    attached_probe = _run(
        ["aws", "iam", "list-attached-role-policies", "--role-name", role_name, "--output", "json"],
        check=False,
        capture=True,
    )
    if attached_probe.returncode != 0:
        raise SetupError(f"Unable to list attached IAM policies for role '{role_name}': {attached_probe.stderr.strip()}")
    attached = json.loads(attached_probe.stdout or "{}").get("AttachedPolicies") or []
    for entry in attached:
        policy_arn = str(entry.get("PolicyArn") or "")
        if not policy_arn:
            continue
        meta_probe = _run(
            ["aws", "iam", "get-policy", "--policy-arn", policy_arn, "--output", "json"],
            check=False,
            capture=True,
        )
        if meta_probe.returncode != 0:
            raise SetupError(f"Unable to read IAM policy metadata for '{policy_arn}': {meta_probe.stderr.strip()}")
        version_id = str((json.loads(meta_probe.stdout or "{}").get("Policy") or {}).get("DefaultVersionId") or "")
        if not version_id:
            continue
        ver_probe = _run(
            [
                "aws", "iam", "get-policy-version",
                "--policy-arn", policy_arn,
                "--version-id", version_id,
                "--output", "json",
            ],
            check=False,
            capture=True,
        )
        if ver_probe.returncode != 0:
            raise SetupError(f"Unable to read IAM policy version '{policy_arn}' ({version_id}): {ver_probe.stderr.strip()}")
        doc = (json.loads(ver_probe.stdout or "{}").get("PolicyVersion") or {}).get("Document")
        documents.append(_parse_policy_document(doc))

    inline_probe = _run(
        ["aws", "iam", "list-role-policies", "--role-name", role_name, "--output", "json"],
        check=False,
        capture=True,
    )
    if inline_probe.returncode != 0:
        raise SetupError(f"Unable to list inline IAM policies for role '{role_name}': {inline_probe.stderr.strip()}")
    for policy_name in json.loads(inline_probe.stdout or "{}").get("PolicyNames") or []:
        pol_probe = _run(
            [
                "aws", "iam", "get-role-policy",
                "--role-name", role_name,
                "--policy-name", str(policy_name),
                "--output", "json",
            ],
            check=False,
            capture=True,
        )
        if pol_probe.returncode != 0:
            raise SetupError(f"Unable to read inline IAM policy '{policy_name}' on '{role_name}': {pol_probe.stderr.strip()}")
        doc = json.loads(pol_probe.stdout or "{}").get("PolicyDocument")
        documents.append(_parse_policy_document(doc))

    return documents


def require_github_actions_role(
    role_name: str,
    *,
    state_bucket: str | None = None,
    repo: str = DEFAULT_REPO,
    environment: str = DEFAULT_ENVIRONMENT,
    expected_sub: str | None = None,
) -> None:
    """Fail fast if the OIDC IAM role is missing, trusts the wrong subject, or lacks state-bucket permissions."""
    sub = expected_sub or resolve_expected_oidc_sub(repo=repo, environment=environment)
    bucket = state_bucket or str(ep.load_profile("recovery-test")["tfStateBucket"])
    probe = _run(["aws", "iam", "get-role", "--role-name", role_name, "--output", "json"], check=False, capture=True)
    if probe.returncode != 0:
        raise SetupError(
            f"IAM role '{role_name}' does not exist yet. Create it first trusting "
            f"'{sub}' (audience 'sts.amazonaws.com') "
            f"with state-bucket permissions for '{bucket}' (see docs/setup.md), then re-run this script."
        )
    role_data = json.loads(probe.stdout or "{}").get("Role") or {}
    trust_doc = _parse_policy_document(role_data.get("AssumeRolePolicyDocument"))
    errors = _validate_oidc_trust_policy(trust_doc, role_name=role_name, expected_sub=sub)
    policy_docs = _load_role_policy_documents(role_name)
    errors.extend(_validate_state_bucket_policies(policy_docs, role_name=role_name, state_bucket=bucket))
    if errors:
        raise SetupError("IAM role validation failed:\n- " + "\n- ".join(errors))


def apply_foundation(config: dict[str, str], *, tf_data_dir: Path | None = None) -> None:
    """Initialize and apply ONLY terraform/layers/00-foundation using an isolated TF_DATA_DIR."""
    data_dir = (tf_data_dir if tf_data_dir is not None else DEFAULT_TF_DATA_DIR).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    tf_env = {**os.environ, "TF_DATA_DIR": str(data_dir)}
    with tempfile.TemporaryDirectory(prefix="recovery-test-foundation-") as tmp:
        tfvars = Path(tmp) / "foundation.tfvars.json"
        tfvars.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        _run([
            "terraform", f"-chdir={FOUNDATION_DIR}", "init", "-reconfigure", "-input=false", "-lockfile=readonly",
            f"-backend-config=bucket={config['state_bucket_name']}",
            f"-backend-config=region={config['aws_region']}",
            "-backend-config=key=foundation/terraform.tfstate",
        ], env=tf_env)
        state_list = _run(
            ["terraform", f"-chdir={FOUNDATION_DIR}", "state", "list"],
            check=False, capture=True, env=tf_env,
        )
        tracked = set(state_list.stdout.splitlines()) if state_list.returncode == 0 else set()
        if "aws_s3_bucket.state" not in tracked:
            _run([
                "terraform", f"-chdir={FOUNDATION_DIR}", "import", "-input=false",
                f"-var-file={tfvars}",
                "aws_s3_bucket.state", config["state_bucket_name"],
            ], env=tf_env)
        _run([
            "terraform", f"-chdir={FOUNDATION_DIR}", "apply", "-input=false",
            f"-var-file={tfvars}",
        ], env=tf_env)


def ensure_age_key(key_path: Path) -> str:
    """Generate an offline age keypair if absent and return only its public recipient."""
    key_path = key_path.expanduser().resolve()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if not key_path.exists():
        os.umask(0o077)
        _run(["age-keygen", "-o", str(key_path)])
    result = _run(["age-keygen", "-y", str(key_path)], capture=True)
    recipient = result.stdout.strip()
    if not recipient.startswith("age1"):
        raise SetupError("Unexpected age recipient format.")
    return recipient


def create_eso_access_key(user_name: str) -> tuple[str, str]:
    """Create an out-of-band access key for the isolated test eso-reader IAM user."""
    existing = json.loads(_run(["aws", "iam", "list-access-keys", "--user-name", user_name, "--output", "json"], capture=True).stdout)
    keys = existing.get("AccessKeyMetadata", [])
    if len(keys) >= 2:
        raise SetupError(f"IAM user {user_name} already has 2 access keys; prune one before creating another.")
    created = json.loads(_run(["aws", "iam", "create-access-key", "--user-name", user_name, "--output", "json"], capture=True).stdout)
    access_key = created["AccessKey"]
    return access_key["AccessKeyId"], access_key["SecretAccessKey"]


def set_github_environment(
    repo: str,
    environment: str,
    variables: dict[str, str],
    secrets: dict[str, str] | None = None,
) -> None:
    """Write non-secret vars and (optionally) secrets into the recovery-test GitHub Environment."""
    for name, value in variables.items():
        _run(["gh", "variable", "set", name, "--repo", repo, "--env", environment, "--body", value])
    if secrets:
        for name, value in secrets.items():
            # Pass secret value via stdin so it never appears in process args or stdout.
            _run(["gh", "secret", "set", name, "--repo", repo, "--env", environment], input_text=value)


def manual_checklist(config: dict[str, str], recipient: str) -> str:
    prefix = config["parameter_prefix"]
    return f"""
Next manual steps (never automated by this script):
1. Create the GitHub OIDC IAM role `{config['github_actions_role_name']}` trusting:
   `repo:{DEFAULT_REPO}:environment:{DEFAULT_ENVIRONMENT}` (audience `sts.amazonaws.com`),
   with state-bucket permissions for `{config['state_bucket_name']}` (matching docs/setup.md)
   and attach the policies created by `00-foundation`.
2. In Tailscale, create separate tags (`tag:test-ci`, `tag:kurza-test-cluster`,
   `tag:kurza-test-k8s-operator`, `tag:kurza-test-k8s-proxy`, `tag:kurza-test-argocd`),
   let the Tailscale Kubernetes operator create and own `svc:argocd-rebuild` automatically
   (do not pre-create it manually in the admin console), restrict runner/node federations
   to `environment:{DEFAULT_ENVIRONMENT}`, and add ACL grants denying access to production endpoints.
3. Populate SSM SecureString parameters under `{prefix}/` in `{config['aws_region']}`:
   - `{prefix}/provisioning/hcloud-token` (isolated Hetzner project token)
   - `{prefix}/provisioning/cf-waf-token` (scoped strictly to `kurza.click`, Zone Read + WAF Edit)
   - `{prefix}/provisioning/ssh-public-key` and `{prefix}/provisioning/ssh-private-key`
   - `{prefix}/networking/cloudflare-external-dns-token` (scoped strictly to `kurza.click`)
   - `{prefix}/networking/tailscale-operator-client-id` and `tailscale-operator-client-secret`
4. Set GitHub Environment `{DEFAULT_ENVIRONMENT}` variables `TS_CLIENT_ID`, `TS_AUDIENCE`,
   `TS_NODE_CLIENT_ID`, `TS_NODE_AUDIENCE`, and secret `POCKET_OPERATOR_IP`.
5. Paste the public `age` recipient (`{recipient}`) into `environments/recovery-test.json` as
   `"pocketBackupAgeRecipient"` (keep the private key strictly offline!).
6. Create the `{DEFAULT_ENVIRONMENT}` GitHub Environment (without a required reviewer gate;
   rehearsal deploys run the Hetzner availability preflight) before dispatching
   `.github/workflows/recovery-test.yml`.
"""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    profile = ep.load_profile("recovery-test")
    role_name = str(profile["awsIamRole"]).rsplit("/", 1)[-1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-bucket", default=profile["tfStateBucket"])
    parser.add_argument("--backup-bucket", default=profile["backupBucket"])
    parser.add_argument("--account-id", default=profile["awsAccountId"])
    parser.add_argument("--role-name", default=role_name)
    parser.add_argument("--eso-user-name", default="kurza-recovery-test-eso-reader")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--age-key-path", type=Path, default=DEFAULT_AGE_KEY_PATH)
    parser.add_argument("--apply", action="store_true", help="Actually create/update AWS resources and GitHub Environment entries.")
    parser.add_argument("--create-eso-key", action="store_true", help="Also create a new out-of-band eso-reader access key and upload it to GitHub.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        config = build_foundation_config(
            state_bucket=args.state_bucket,
            backup_bucket=args.backup_bucket,
            account_id=args.account_id,
            github_actions_role_name=args.role_name,
            eso_reader_user_name=args.eso_user_name,
        )
    except (SetupError, ep.ProfileError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print("Validated isolated recovery-test 00-foundation configuration:")
    print(json.dumps(config, indent=2))
    print(f"State key: s3://{config['state_bucket_name']}/foundation/terraform.tfstate")
    print(f"GitHub Environment: {args.repo} -> {DEFAULT_ENVIRONMENT}")
    if not args.apply:
        print("\nDry run only. Re-run with --apply (and interactive confirmation) to provision 00-foundation.")
        print(manual_checklist(config, "<generated on --apply>"))
        return 0

    confirm = input(f"\nType 'apply-recovery-test-foundation' to apply 00-foundation to {config['state_bucket_name']}: ").strip()
    if confirm != "apply-recovery-test-foundation":
        print("Aborted.")
        return 1

    try:
        ensure_state_bucket(config["state_bucket_name"], config["aws_region"])
        require_github_actions_role(
            config["github_actions_role_name"],
            state_bucket=config["state_bucket_name"],
            repo=args.repo,
        )
        apply_foundation(config)
        recipient = ensure_age_key(args.age_key_path)
        variables = {
            "ESO_AWS_CREDENTIALS_REVISION": "1",
        }
        secrets = None
        if args.create_eso_key:
            key_id, secret_key = create_eso_access_key(config["eso_reader_user_name"])
            secrets = {
                "ESO_AWS_ACCESS_KEY_ID": key_id,
                "ESO_AWS_SECRET_ACCESS_KEY": secret_key,
            }
        set_github_environment(args.repo, DEFAULT_ENVIRONMENT, variables, secrets)
        print("\nFoundation setup complete (secrets were not printed).")
        print(manual_checklist(config, recipient))
        return 0
    except (SetupError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
