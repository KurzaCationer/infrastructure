# Setup

Configure AWS, Hetzner Cloud, Bitwarden Secrets Manager, Tailscale and GitHub
Actions before deploying. Public endpoints also require the
[Cloudflare settings](operations.md#application-ingress).

## AWS state

The S3 bucket and IAM role are managed outside this repository.

- Enable bucket versioning and encryption; block public access.
- Allow GitHub OIDC audience `sts.amazonaws.com` and subject
  `repo:OWNER/REPOSITORY:ref:refs/heads/DEFAULT_BRANCH`.
- Grant `s3:ListBucket` for `cluster/*`, `bootstrap/*` and `identity/*`;
  `s3:GetObject`/`s3:PutObject` for each `terraform.tfstate`;
  and `s3:GetObject`/`s3:PutObject`/`s3:DeleteObject` for each
  `terraform.tfstate.tflock`.
- Allow `s3:GetObject` and `s3:PutObject` on `cluster/deployment-status` and listing with that prefix. No delete permission is needed for the marker.
- Grant KMS access if the bucket uses a customer-managed key.

The workflow restricts AWS authentication to account `154009488279`.
If the account changes, update the account check in [AWS state access](../.github/actions/aws/action.yml). The role needs to support one-hour sessions. Actions renews the session before long Terraform operations.

## Tailscale

Enable MagicDNS and HTTPS certificates. Reserve the Service name `argocd`.

| Identity | Permissions | Tag |
| --- | --- | --- |
| GitHub runner federation | Writable `auth_keys` | `tag:ci` |
| Node enrollment federation | Writable `auth_keys` | `tag:kurza-cluster` |
| Kubernetes operator OAuth client | Write: General / Services, Devices / Core, Keys / Auth Keys | `tag:kurza-k8s-operator` |

Restrict both federated identities to this repository's default branch.
Record each client ID and configured audience in GitHub.

### Cluster access policy

Cloud-init starts [Tailscale SSH](https://tailscale.com/docs/features/tailscale-ssh)
before Terraform connects. Keep `enable_tailscale_ssh = true` and both public
firewall sources null in [main.tf](../terraform/layers/01-cluster/main.tf). Port 22 on
the node's Tailscale address is handled by `tailscaled`. A network grant permits
the connection and a separate SSH rule authorizes the Unix login. Port 6443
still requires Kubernetes credentials.

The example uses the tailnet owner as the operator. Use an explicit group of
approved operators if needed and test each login. Only the runner gets
unattended root access. A tagged source cannot complete an interactive
`check`. Restrict who can assign `tag:ci` or change the federation trust.

Merge the relevant entries into the policy maintained for your tailnet.
Replace `you@example.com` with the owner's actual login. Review existing grants,
ACLs and SSH rules for wider access, including wildcard rules. Adding a narrow
grant leaves wider ones in effect.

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

Use a dedicated proxy tag if additional proxies need different access.

Run the [policy tests](https://tailscale.com/docs/reference/syntax/policy-file#tests)
against the complete policy in Tailscale before deployment. The `deny` entries
are assertions. They do not revoke access. Confirm the tested revision is live
and check the attached Hetzner firewall for any public TCP 22 or 6443 rule,
including IPv6 and port ranges. Verify [console recovery](access.md#hetzner-console-recovery)
before changing access and follow the [rebuild checks](access.md#rebuild-verification).

## Bitwarden

Store the Hetzner Read & Write API token, SSH public key and matching unencrypted
private key in Secrets Manager. Keep both SSH inputs for kube-hetzner and the
Terraform provisioners. Supplying the key does not establish how a session
authenticated. Store the Tailscale operator OAuth client ID and
secret as separate records. Create an identity project for generated secrets.
Store a dedicated Cloudflare WAF token in Bitwarden with Zone Read and Zone
WAF Edit limited to the zone serving Pocket ID. Actions resolves the zone
from [the Pocket ID hostname](../argocd/pocket-host.txt) and the zones visible to this token.

| Machine account token | Required access |
| --- | --- |
| `BWS_ACCESS_TOKEN` | Read cluster credentials and Cloudflare WAF token; read/write identity project |
| `BWS_OPERATOR_ACCESS_TOKEN` | Read operator OAuth credentials, both Cloudflare DNS tokens and identity project |

## GitHub Actions settings

Configure repository Actions secrets and variables:

| Type | Name | Value |
| --- | --- | --- |
| Variable | `TF_STATE_BUCKET` | Existing S3 bucket |
| Variable | `AWS_REGION` | Bucket region |
| Variable | `AWS_IAM_ROLE` | GitHub OIDC role ARN |
| Secret | `BWS_ACCESS_TOKEN` | Provisioning machine-account token |
| Secret | `BWS_OPERATOR_ACCESS_TOKEN` | Operator machine-account token |
| Secret | `POCKET_OPERATOR_IP` | Public IPv4 and/or IPv6 addresses used exclusively by the enrollment operator, one per line |
| Variable | `BWS_ORGANIZATION_ID` | Organization UUID |
| Variable | `BWS_IDENTITY_PROJECT_ID` | Identity project UUID |
| Variable | `BWS_SECRET_IDS` | Cluster credential and WAF token UUIDs, JSON below |
| Variable | `BWS_OPERATOR_SECRET_IDS` | OAuth credential UUIDs; JSON below |
| Variable | `BWS_OPERATOR_ACCESS_TOKEN_REVISION` | Positive integer; increment on rotation; default `1` |
| Variable | `TS_MAGICDNS_DOMAIN` | Tailnet domain, e.g. `example-tailnet.ts.net` |
| Variable | `TS_CLIENT_ID` | Runner federation client ID |
| Variable | `TS_AUDIENCE` | Runner federation audience |
| Variable | `TS_NODE_CLIENT_ID` | Node federation client ID |
| Variable | `TS_NODE_AUDIENCE` | Node federation audience |
| Variable | `BWS_API_URL` | Optional; default `https://api.bitwarden.com` |
| Variable | `BWS_IDENTITY_API_URL` | Optional; default `https://identity.bitwarden.com` |

`BWS_SECRET_IDS`

```json
{
  "hcloud_token": "HETZNER_TOKEN_SECRET_UUID",
  "cf_waf_token": "CLOUDFLARE_WAF_TOKEN_SECRET_UUID",
  "ssh_public_key": "PUBLIC_KEY_SECRET_UUID",
  "ssh_private_key": "PRIVATE_KEY_SECRET_UUID"
}
```

`BWS_OPERATOR_SECRET_IDS`

```json
{
  "client_id": "CLIENT_ID_SECRET_UUID",
  "client_secret": "CLIENT_SECRET_SECRET_UUID"
}
```

For Bitwarden EU, use `https://api.bitwarden.eu` and
`https://identity.bitwarden.eu`.

## Deployment

Follow the [cutover checklist](operations.md#cutover) before the first dispatch. The repository and branch in the root chart and GitOps sources assume this will replace the contents of KurzaCationer/infrastructure on main. Private source repositories need Argo CD read access.

The three workflows that change infrastructure share the same concurrency group. They read the current main checkout and live S3 marker after acquiring the lock. They use [GitHub's multi-run queue](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency). Deploy and Destroy use Actions read permission to check the dispatch time against the marker. Manual retries require a new dispatch. The separate image job has read-only repository access and no OIDC permission.

For local maintenance, authenticate GitHub CLI with permission to dispatch and watch workflows. The scripts use the [workflow dispatch API](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event) on GitHub.com and follow the returned run ID. Use the same repository for the pause, enrollment and resume.
