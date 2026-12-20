# Prepare the installation

Use this checklist before the first [Deploy](../.github/workflows/deploy.yml). The workflows target `KurzaCationer/infrastructure` on `main`. If a previous installation exists, start with [cutover](operations.md#cutover).

## 1. Prepare hosting and state

- **Hetzner.** Check CAX21 capacity in `nbg1` and independent [console access](access.md#hetzner-console-recovery). Use an existing matching Leap Micro ARM snapshot or request a billable build during installation.
- **AWS.** Create a private, versioned, encrypted S3 bucket. Configure a one-hour [GitHub OIDC role](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) for the repository’s `main` ref and audience `sts.amazonaws.com`. The [AWS action](../.github/actions/aws/action.yml) requires account `154009488279`.
- **State access.** Allow bucket listing for `cluster/`, `bootstrap/` and `identity/`, plus `s3:GetBucketVersioning` on the bucket. Grant read/write on each `terraform.tfstate` and `cluster/deployment-status`. Allow read, write and delete on the three `terraform.tfstate.tflock` files. For the [disaster-recovery state reset](../.github/workflows/disaster-recovery-reset.yml), also grant `s3:PutObject` and `s3:GetObject` (no delete) on `archive/*` so archived copies are verified with SHA-256 before active states are reset. Include KMS permissions if applicable. [S3 backend permissions](https://developer.hashicorp.com/terraform/language/backend/s3#permissions-required)
- **Backup bucket.** Create a separate private, versioned, encrypted S3 bucket with 30-day retention (35-day noncurrent version expiration) for `pocket-id/`. Grant the GitHub OIDC role `s3:ListBucket` (prefix `pocket-id/*`) and `s3:PutObject` on `pocket-id/*` without delete permissions.
- **Foundation layer.** After the state bucket, GitHub OIDC role, and `tf-state-access` policy exist, apply [`terraform/layers/00-foundation`](../terraform/layers/00-foundation/versions.tf) **locally** with admin AWS credentials (never from CI). It manages the backup bucket, backup IAM policy, state bucket settings, and SSM IAM policies; see [ADR 0004](adr/0004-isolate-persistent-foundation-layer.md).

## 2. Configure private access

Enable MagicDNS and HTTPS certificates. Reserve `svc:argocd`. Restrict both federations to this repository’s `main` branch.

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

## 3. Prepare Cloudflare and Bitwarden

Use [Full (strict)](https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/), Universal SSL and proxied DNS. Keep interactive challenges and Rocket Loader off the login endpoints.

| Store in Bitwarden Secrets Manager | Reference |
| --- | --- |
| Hetzner read/write token, SSH public key and matching unencrypted private key for provisioning | `BWS_SECRET_IDS` below |
| Dedicated Pocket ID token with Zone Read and Zone WAF Edit for the login zone | `cf_waf_token` below |
| Two DNS tokens with Zone Read and DNS Edit for their respective zones | [Ingress values](../argocd/charts/public-ingress/values.yaml) |
| Separate Tailscale operator client ID and secret | [Operator values](../argocd/charts/tailscale-operator/values.yaml) |

Create an identity project for generated secrets. Check the [machine account permissions](security.md#bitwarden-access) and verify that the chart references identify the intended records. The branch expects Bitwarden US.

## 4. Set GitHub Actions inputs

| Repository secrets | Value |
| --- | --- |
| `BWS_ACCESS_TOKEN` | Provisioning machine account token |
| `BWS_OPERATOR_ACCESS_TOKEN` | Shared in-cluster reader token |
| `POCKET_OPERATOR_IP` | Dedicated public operator IPs, one per line. Include IPv4 and IPv6 if used. No CIDRs. |

| Repository variables | Value |
| --- | --- |
| `TF_STATE_BUCKET`, `BACKUP_BUCKET`, `AWS_REGION`, `AWS_IAM_ROLE` | State bucket, backup bucket, region and role ARN |
| `POCKET_BACKUP_AGE_RECIPIENT` | Offline `age` public key (`age1...` / `age1pq1...`) for automated backups |
| `BWS_ORGANIZATION_ID`, `BWS_IDENTITY_PROJECT_ID` | Organization and identity project UUIDs |
| `BWS_OPERATOR_ACCESS_TOKEN_REVISION` | Positive integer, initially `1`. Increment on rotation. |
| `TS_MAGICDNS_DOMAIN` | Tailnet suffix ending in `.ts.net` |
| `TS_CLIENT_ID`, `TS_AUDIENCE` | Runner federation |
| `TS_NODE_CLIENT_ID`, `TS_NODE_AUDIENCE` | Node federation |
| `BWS_SECRET_IDS` | JSON object with record UUIDs as shown below |

```json
{
  "hcloud_token": "HETZNER_TOKEN_SECRET_UUID",
  "cf_waf_token": "CLOUDFLARE_WAF_TOKEN_SECRET_UUID",
  "ssh_public_key": "PUBLIC_KEY_SECRET_UUID",
  "ssh_private_key": "PRIVATE_KEY_SECRET_UUID"
}
```

Leave `BWS_API_URL` and `BWS_IDENTITY_API_URL` unset for US defaults. Changing those variables alone leaves [the operator](../argocd/root/templates/bitwarden-operator.yaml) on US endpoints. [Manifest validation](../tests/check_manifests.py) also expects US values.

## 5. Check readiness

Confirm Argo CD can read both source repositories, [Validate](../.github/workflows/validate.yml) passed, and the target state is appropriate for [installation](operations.md#cutover). Stop if any account, domain or credential points to a different installation.
