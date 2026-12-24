# Prepare the installation

Use this checklist before the first [Deploy](../.github/workflows/deploy.yml). The workflows target `KurzaCationer/infrastructure` on `main`. If a previous installation exists, start with [cutover](operations.md#cutover).

## 1. Prepare hosting and state

- **Hetzner.** Check CAX21 capacity in `nbg1` and independent [console access](access.md#hetzner-console-recovery). Use an existing matching Leap Micro ARM snapshot or request a billable build during installation.
- **AWS.** Create a private, versioned, encrypted S3 bucket. Configure a one-hour [GitHub OIDC role](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) for the repository’s `main` ref and audience `sts.amazonaws.com`. The [AWS action](../.github/actions/aws/action.yml) requires account `154009488279`.
- **State access.** Allow bucket listing for `cluster/`, `bootstrap/` and `identity/`, plus `s3:GetBucketVersioning` on the bucket. Grant read/write on each `terraform.tfstate` and `cluster/deployment-status`. Allow read, write and delete on the three `terraform.tfstate.tflock` files. For the [disaster-recovery state reset](../.github/workflows/disaster-recovery-reset.yml), also grant `s3:PutObject` and `s3:GetObject` (no delete) on `archive/*` so archived copies are verified with SHA-256 before active states are reset. Include KMS permissions if applicable. [S3 backend permissions](https://developer.hashicorp.com/terraform/language/backend/s3#permissions-required)
- **Backup bucket.** Create a separate private, versioned, encrypted S3 bucket with 30-day retention (35-day noncurrent version expiration) for `pocket-id/`. Grant the GitHub OIDC role `s3:ListBucket` (prefix `pocket-id/*`) and `s3:PutObject` on `pocket-id/*` without delete permissions.
- **Foundation layer.** After the state bucket, GitHub OIDC role, and `tf-state-access` policy exist, apply [`terraform/layers/00-foundation`](../terraform/layers/00-foundation/versions.tf) **locally** with admin AWS credentials (never from CI). It manages the backup bucket, backup IAM policy, state bucket settings, and SSM IAM policies; see [ADR 0004](adr/0004-isolate-persistent-foundation-layer.md).

## 2. Configure private access

Enable MagicDNS and HTTPS certificates. Let the Tailscale Kubernetes operator create and own `svc:argocd` automatically (do not manually pre-create it in the Tailscale admin console, or the operator will refuse to adopt it). Restrict both federations to this repository’s `main` branch.

| Tailscale identity | Access | Tag |
| --- | --- | --- |
| Runner federation | Write auth keys | `tag:ci` |
| Node federation | Write auth keys | `tag:kurza-cluster` |
| Operator OAuth client | Write Services, Devices Core and Auth Keys | `tag:kurza-k8s-operator` |

### Cluster access policy

Allow the runner and operator to reach TCP 22 and 6443. [Tailscale SSH](https://tailscale.com/docs/features/tailscale-ssh) also needs a login rule. Only CI gets unattended root access. Operators authenticate interactively. Keep public SSH and API access closed.

<details>
<summary>Example tailnet policy and tests</summary>

Merge these entries into the existing policy. Replace `you@example.com` with the tailnet owner’s login. Adapt the owner rules and tests together if using an operator group.

```json
{
  "tagOwners": {
    "tag:ci": ["autogroup:owner"],
    "tag:kurza-cluster": ["autogroup:owner"],
    "tag:kurza-k8s-operator": ["autogroup:admin"],
    "tag:kurza-k8s-proxy": ["tag:kurza-k8s-operator"],
    "tag:kurza-argocd": ["tag:kurza-k8s-operator"]
  },
  "autoApprovers": {
    "services": {
      "tag:kurza-argocd": ["tag:kurza-k8s-proxy"]
    }
  },
  "grants": [
    {
      "src": ["tag:ci", "autogroup:owner"],
      "dst": ["tag:kurza-cluster"],
      "ip": ["tcp:22", "tcp:6443"]
    },
    {
      "src": ["you@example.com"],
      "dst": ["svc:argocd", "tag:kurza-k8s-proxy"],
      "ip": ["tcp:443"]
    }
  ],
  "ssh": [
    {
      "action": "accept",
      "src": ["tag:ci"],
      "dst": ["tag:kurza-cluster"],
      "users": ["root"]
    },
    {
      "action": "check",
      "src": ["autogroup:owner"],
      "dst": ["tag:kurza-cluster"],
      "users": ["root"]
    }
  ],
  "tests": [
    {"src": "tag:ci", "proto": "tcp", "accept": ["tag:kurza-cluster:22", "tag:kurza-cluster:6443"]},
    {"src": "you@example.com", "proto": "tcp", "accept": ["tag:kurza-cluster:22", "tag:kurza-cluster:6443"]},
    {"src": "tag:kurza-k8s-proxy", "proto": "tcp", "deny": ["tag:kurza-cluster:22", "tag:kurza-cluster:6443"]}
  ],
  "sshTests": [
    {"src": "tag:ci", "dst": ["tag:kurza-cluster"], "accept": ["root"], "deny": ["nobody"]},
    {"src": "you@example.com", "dst": ["tag:kurza-cluster"], "check": ["root"]},
    {"src": "tag:kurza-k8s-proxy", "dst": ["tag:kurza-cluster"], "deny": ["root"]}
  ]
}
```

</details>

Run the [policy tests](https://tailscale.com/docs/reference/syntax/policy-file#tests) on the complete policy. Deny assertions cannot revoke broader grants. Stop if unauthorized sources have access.

## 3. Prepare Cloudflare and AWS SSM Parameter Store

Use [Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/), Universal SSL and proxied DNS. Keep interactive challenges and Rocket Loader off the login endpoints.

Store manually managed secrets as `SecureString` (`Standard` tier, `$0/mo`, ≤ 4,096 bytes each) under `/kurza-infrastructure/` in `eu-central-1`. Generated identity parameters are created by `02-bootstrap` and `03-identity`; see [security.md](security.md#aws-ssm-parameter-store-and-eso-access).

| SSM Parameter | Contents |
| --- | --- |
| `/kurza-infrastructure/provisioning/hcloud-token` | Hetzner read/write token |
| `/kurza-infrastructure/provisioning/cf-waf-token` | Pocket ID Cloudflare token (Zone Read + Zone WAF Edit) |
| `/kurza-infrastructure/provisioning/ssh-public-key` | Provisioning SSH public key |
| `/kurza-infrastructure/provisioning/ssh-private-key` | Matching unencrypted SSH private key |
| `/kurza-infrastructure/networking/cloudflare-external-dns-token` | DNS token for `kurza.nl` / `dylannas.nl` |
| `/kurza-infrastructure/networking/cloudflare-external-dns-melanie-token` | DNS token for `melanievandegraaf.nl` |
| `/kurza-infrastructure/networking/tailscale-operator-client-id` | Tailscale operator OAuth client ID |
| `/kurza-infrastructure/networking/tailscale-operator-client-secret` | Tailscale operator OAuth client secret |

## 4. Set GitHub Actions inputs

Configure two GitHub Environments (`production` and `recovery-test`; see [ADR 0006](adr/0006-isolate-recovery-rehearsals.md)):

- **`production`**: no required reviewers (so nightly backups and `main` pushes run unattended), deployment branches restricted to `main`.
- **`recovery-test`**: no required reviewer gate (fresh installs check Hetzner `cax21` availability via `radar.iodev.org/cloud-status` and fall back across `nbg1`/`fsn1`/`hel1`); keep deployment branches open to working/Graphite branches so PRs can be rehearsed before merge.

> [!IMPORTANT]
> Moving production workflows into `environment: production` changes their GitHub OIDC `sub` claim from `repo:KurzaCationer/infrastructure:ref:refs/heads/main` to `repo:KurzaCationer/infrastructure:environment:production`. Before merging the workflow PR, add the `:environment:production` subject alongside `:ref:refs/heads/main` on both the AWS IAM role trust policy and the Tailscale runner/node federations. After verifying a `production` run, remove the old `:ref:refs/heads/main` subject.

| Environment secrets | Value |
| --- | --- |
| `ESO_AWS_ACCESS_KEY_ID`, `ESO_AWS_SECRET_ACCESS_KEY` | Access key pair for the environment's `eso-reader` IAM user (production: `scripts/rotate-secret.py eso-key`; test: `scripts/setup-rehearsal-foundation.py --apply --create-eso-key`) |
| `POCKET_OPERATOR_IP` | Dedicated public operator IPs (or public IPv6 `/64` CIDRs for privacy-rotated LAN subnets), one per line. Include IPv4 and IPv6 if used. No IPv4 CIDRs or IPv6 prefixes other than `/64`. |

| Environment variables | Value |
| --- | --- |
| `ESO_AWS_CREDENTIALS_REVISION` | Positive integer, initially `1`. Increment on rotation (handled by `scripts/rotate-secret.py eso-key`). |
| `TS_CLIENT_ID`, `TS_AUDIENCE` | Runner federation (rotatable per environment) |
| `TS_NODE_CLIENT_ID`, `TS_NODE_AUDIENCE` | Node federation (rotatable per environment) |

Non-rotating identifiers (`awsRegion`, `awsAccountId`, `awsIamRole`, `tfStateBucket`, `backupBucket`, `tailscaleMagicDnsDomain`, `pocketBackupAgeRecipient`, domains, Tailscale tags/service, and SSM prefix) live in [`environments/production.json`](../environments/production.json) and [`environments/recovery-test.json`](../environments/recovery-test.json) and are loaded automatically by `environment_profile.py github-env`.

### Pre-rehearsal manual checks (Phase 4 leftovers)

- Confirm obsolete `BWS_*` GitHub secrets/variables and retired Bitwarden Secrets Manager records have been removed.
- Confirm `cf-waf-token` is a dedicated Cloudflare token scoped strictly to Pocket ID WAF rules (not reused elsewhere).
- Plan moving local admin AWS CLI usage (used for `00-foundation` and `scripts/setup-rehearsal-foundation.py`) off the AWS root user to an IAM admin/SSO profile.
- Provision the isolated `recovery-test` foundation with `python3 scripts/setup-rehearsal-foundation.py` (dry-run by default; pass `--apply --create-eso-key` after reviewing) and complete the Tailscale/SSM checklist it prints.

## 5. Check readiness

Confirm Argo CD can read both source repositories, [Validate](../.github/workflows/validate.yml) passed, and the target state is appropriate for [installation](operations.md#cutover). Stop if any account, domain or credential points to a different installation.
