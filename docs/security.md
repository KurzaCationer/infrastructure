# Credentials

Restrict access to Terraform state, saved plans, kubeconfigs and backups.
State includes cluster credentials, generated identity secrets and potentially
node enrollment keys. Enrollment keys also appear in Hetzner cloud-init data.
Historical S3 state versions retain old credentials.

## Credential rotation

| Credential | Action |
| --- | --- |
| Tailscale operator OAuth | Update Bitwarden, wait for synchronization, then run `kubectl -n tailscale rollout restart deployment/operator`. |
| Bitwarden operator token | Update `BWS_OPERATOR_ACCESS_TOKEN`, increment `BWS_OPERATOR_ACCESS_TOKEN_REVISION`, then run **Deploy**. |
| Pocket ID encryption key | Preserve it with the database. Follow the [key recovery and retirement reference](pocket-id-encryption-key.md). |

The operator token must be available during both plan and apply, including
destroy. Its rotation applies to all bootstrap-managed `bitwarden-auth` Secrets.

## Node enrollment

Local applies require a fresh enrollment key for durable nodes tagged
`tag:kurza-cluster`. Revoke it after use, including failed runs.

If CI enrollment-key cleanup fails, revoke the key in Tailscale. Keys expire
after one hour; revocation leaves enrolled nodes connected.

## Access boundaries

GitHub Actions uses OIDC for AWS and Tailscale. The node identity receives a single-use key for one durable node. The runner joins separately. The Bitwarden machine credentials are passed to consuming steps. Never publish Terraform JSON or raw provider errors.

The same read-only operator token still reaches five namespaces. Anyone who can read the token can use its Bitwarden project permissions. Restrict namespace administration accordingly. Mappings limit the contents synchronized into Kubernetes Secrets. They do not narrow the machine account's own access.

Rotate each DNS credential independently in Bitwarden. Wait for synchronization in cert-manager and its matching ExternalDNS namespace, restart the affected DNS controller and verify records and certificate renewal before revoking the old token. Keep the dedicated enrollment WAF token separate. When operator addresses change, restrict Pocket ID again and verify denied and allowed access before releasing it.
