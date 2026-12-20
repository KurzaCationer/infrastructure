# Use AWS SSM Parameter Store and External Secrets Operator

We are replacing Bitwarden Secrets Manager (`sm-operator`, `bitwarden-secrets` Terraform provider, and `bitwarden/sm-action`) with AWS SSM Parameter Store (**Standard tier**, default AWS-managed key `alias/aws/ssm`, `$0/mo`) and External Secrets Operator (ESO). Parameters are split into three prefixes matching the least-privilege boundaries in [security.md](../security.md):

- `/kurza-infrastructure/provisioning/*` — read-only for the GitHub Actions OIDC role (`hcloud-token`, `cf-waf-token`, `ssh-public-key`, `ssh-private-key`); denied to ESO.
- `/kurza-infrastructure/networking/*` — read-only for ESO (`cloudflare-external-dns-token`, `cloudflare-external-dns-melanie-token`, `tailscale-operator-client-id`, `tailscale-operator-client-secret`); denied to CI.
- `/kurza-infrastructure/identity/*` — read/write for the GitHub Actions OIDC role (`pocket-id-encryption-key`, `pocket-id-provisioning-api-key`, `argocd-pocket-id-client-secret`); ESO may read only `pocket-id-*` (excluding `argocd-pocket-id-client-secret`).

ESO authenticates via a dedicated, read-only IAM user (`kurza-infrastructure-eso-reader`) whose credentials live in a single Kubernetes Secret in the `external-secrets` namespace (written by `02-bootstrap` via write-only `data_wo`), exposed through one `ClusterSecretStore` allowlisted to `[tailscale, external-dns, external-dns-melanie, pocket-id, cert-manager]`. `03-identity` continues writing `argocd/argocd-pocket-id` directly rather than adding `argocd` to the `ClusterSecretStore` allowlist.

## Considered Options

- **Bitwarden Secrets Manager Free**: Dropped because its 2-user and 3-project limits blocked separating provisioning, networking, and identity credentials, and kept a second secrets vendor outside AWS.
- **AWS IAM Roles Anywhere**: Rejected because AWS Private CA carries a high recurring cost (~$400/mo), and a self-signed CA adds certificate-lifecycle complexity to a single-node cluster.
- **Self-hosted OIDC issuer for k3s service accounts**: Rejected because it requires publishing and maintaining an external JWKS endpoint and pinning API server issuer flags.
- **Customer-managed KMS key (CMK)**: Rejected because it costs $1/mo while IAM path-scoped policies with `alias/aws/ssm` already enforce per-prefix isolation on Standard tier.

## Consequences

- The `eso-reader` access key pair is created and rotated out-of-band (never stored in `foundation/terraform.tfstate`) using a single local operator script that performs dual-key zero-downtime rotation and supports other manually rotated credentials.
- Generated SSM parameters remain owned by `02-bootstrap` and `03-identity` (cleanly removed on `destroy.yml`) with `overwrite = true` and `lifecycle { ignore_changes = [value] }` so orphan parameters do not block a **Full rebuild** and `deploy.yml` never reverts a restored `pocket-id-encryption-key`.
- `deploy.yml`'s `image` job assumes the GitHub OIDC role (`id-token: write`) to fetch `hcloud-token` with `::add-mask::`, and `scripts/restore-pocket-id.py` and `.github/scripts/dr_reset.py` target SSM instead of Bitwarden.
- Temporary `import` and `removed` migration blocks are deleted once the final Bitwarden-retirement PR completes.
