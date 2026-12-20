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

For routine rotation, verify the replacement before revoking the old credential. Revoke compromised credentials promptly. Use [`scripts/rotate-secret.py`](../scripts/rotate-secret.py) locally (never in CI):

| Credential | Command and verification |
| --- | --- |
| ESO IAM access key | `python3 scripts/rotate-secret.py eso-key` creates a second key, updates GitHub Secrets, and increments `ESO_AWS_CREDENTIALS_REVISION`. Run Deploy, verify `ClusterSecretStore/aws-ssm` is `Valid` and all 6 `ExternalSecret`s are `SecretSynced`, then run `--prune <OLD_ACCESS_KEY_ID>`. |
| Hetzner token | `python3 scripts/rotate-secret.py hcloud-token`. Verify on the next approved Deploy or image build before revoking the old token. |
| Tailscale operator OAuth | `python3 scripts/rotate-secret.py tailscale-operator-client-secret`. Force-sync `tailscale/tailscale-operator-oauth`, run `kubectl -n tailscale rollout restart deployment/operator`, and verify private Argo CD access. |
| DNS tokens | Rotate one account at a time (`cloudflare-external-dns-token` or `cloudflare-external-dns-melanie-token`). Force-sync `cert-manager` and the affected DNS namespace, restart that controller, and check records and certificate renewal. |
| Enrollment WAF | `python3 scripts/rotate-secret.py cf-waf-token`. [Restrict and verify access](pocket-id.md#administrator-enrollment) before release. |
| Pocket ID encryption key | Preserve the [matching key](pocket-id-encryption-key.md) for the lifetime of the database. `scripts/rotate-secret.py` explicitly refuses to rotate it. |

## Node enrollment

The [node key](../.github/scripts/tailscale_enrollment.py) is single-use, expires after one hour and enrolls a durable node. [Deploy](../.github/workflows/deploy.yml) attempts revocation even after failure. Revoke it manually after local runs or failed cleanup.
