# Credentials and recovery access

Terraform state and its history hold admin credentials and identity secrets. Cloud-init receives the node key. Keep state, plans, kubeconfigs, raw provider output, backups and receipts out of Git, logs and artifacts.

## AWS SSM Parameter Store and ESO access

Secrets are stored in **AWS SSM Parameter Store** (`eu-central-1`, Standard tier, default `alias/aws/ssm`, `$0/mo`) and synced into Kubernetes by **External Secrets Operator** (ESO). See [ADR 0005](adr/0005-use-aws-ssm-and-external-secrets.md).

| Path prefix | Parameters | Who may access |
| --- | --- | --- |
| `/kurza-infrastructure/provisioning/*` | `hcloud-token`, `cf-waf-token`, `ssh-public-key`, `ssh-private-key` | GitHub Actions OIDC role: read-only. ESO: denied. |
| `/kurza-infrastructure/networking/*` | `cloudflare-external-dns-token`, `cloudflare-external-dns-melanie-token`, `tailscale-operator-client-id`, `tailscale-operator-client-secret` | ESO IAM user: read-only. CI: denied. Operator writes manually. |
| `/kurza-infrastructure/identity/*` | `pocket-id-encryption-key`, `pocket-id-provisioning-api-key`, `argocd-pocket-id-client-secret` | GitHub Actions OIDC role: read/write/delete (plus metadata-only `ssm:DescribeParameters`). ESO IAM user: read-only on `pocket-id-*` only (excluding `argocd-pocket-id-client-secret`). |

The `kurza-infrastructure-eso-reader` IAM user's access key is stored only in GitHub Secrets (`ESO_AWS_ACCESS_KEY_ID` / `ESO_AWS_SECRET_ACCESS_KEY`), never in `foundation/terraform.tfstate`. `02-bootstrap` writes it to **one** Secret (`external-secrets/aws-ssm-auth`) via write-only `data_wo`. `ClusterSecretStore/aws-ssm` allowlists only `tailscale`, `external-dns`, `external-dns-melanie`, `pocket-id`, and `cert-manager`. `03-identity` writes `argocd/argocd-pocket-id` directly.

## Rotate a credential

For routine rotation, verify the replacement before revoking the old credential. Revoke compromised credentials promptly. Use [`scripts/rotate-secret.py`](../scripts/rotate-secret.py) locally (never in CI). Run it with no arguments to list all rotatable targets, modes, and destinations; pass multiple targets to chain rotations in one session (reusing runtime bootstrap credentials in memory per account).

Runtime-only bootstrap credentials (never stored in SSM, GitHub, or Terraform state) can be passed via env var or pasted interactively when prompted:

- `CF_BOOTSTRAP_TOKEN` — primary Cloudflare account (`Account API Tokens: Write`, `Zone: Read`) for `cf-waf-token` and `cloudflare-external-dns-token`.
- `CF_MELANIE_BOOTSTRAP_TOKEN` — separate Cloudflare account for `cloudflare-external-dns-melanie-token`.
- `TS_ADMIN_API_KEY` — Tailscale admin API access token for `tailscale-operator-oauth`.

| Credential | Command and verification |
| --- | --- |
| ESO IAM access key | `python3 scripts/rotate-secret.py eso-key` creates a second key, updates GitHub Secrets, and increments `ESO_AWS_CREDENTIALS_REVISION`. After running Deploy, confirm interactively (or pass `--prune <OLD_ACCESS_KEY_ID>`) once `ClusterSecretStore/aws-ssm` is `Valid` and all 6 `ExternalSecret`s are `SecretSynced`. |
| Hetzner token | `python3 scripts/rotate-secret.py hcloud-token` (manual only — Hetzner has no token API). Verify on the next approved Deploy or image build before revoking the old token. |
| Tailscale operator OAuth | `python3 scripts/rotate-secret.py tailscale-operator-oauth` (alias: `tailscale-operator-client-secret`) creates a new OAuth client (`services`, `devices:core`, `auth_keys` on `tag:kurza-k8s-operator`), writes both client ID and secret to SSM, verifies token exchange, force-syncs `tailscale/tailscale-operator-oauth`, restarts `deployment/operator`, waits for readiness, and prompts to prune the old client after you verify private Argo CD access. |
| DNS tokens | `python3 scripts/rotate-secret.py cloudflare-external-dns-token` or `cloudflare-external-dns-melanie-token` (optional `--ttl-days <N>`) creates a zone-scoped Account API Token (`Zone Read`, `DNS Write`), verifies it, force-syncs `cert-manager` and the affected DNS namespace, restarts that controller, and prompts to prune the old token. |
| Enrollment WAF | `python3 scripts/rotate-secret.py cf-waf-token` (optional `--ttl-days <N>`) creates a zone-scoped Account API Token (`Zone Read`, `Zone WAF Write`) for the zone serving `pocket-host.txt`, verifies token and WAF ruleset access, and prompts to prune the old token. [Restrict and verify access](pocket-id.md#administrator-enrollment) before release. |
| Pocket ID encryption key | Preserve the [matching key](pocket-id-encryption-key.md) for the lifetime of the database. `scripts/rotate-secret.py` explicitly refuses to rotate it. |

Pass `--manual` (or `--from-stdin`) on Cloudflare/Tailscale targets to paste a console-minted value instead of calling provider APIs, and `--no-verify` to skip automated `kubectl`/prune prompts (use `--prune <ID>` later).

## Node enrollment

The [node key](../.github/scripts/tailscale_enrollment.py) is single-use, expires after one hour and enrolls a durable node. [Deploy](../.github/workflows/deploy.yml) attempts revocation even after failure. Revoke it manually after local runs or failed cleanup.
