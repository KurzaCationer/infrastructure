# Credentials and recovery access

Terraform state and its history hold admin credentials and identity secrets. Cloud-init receives the node key. Keep state, plans, kubeconfigs, raw provider output, backups and receipts out of Git, logs and artifacts.

## Bitwarden access

The [bootstrap layer](../terraform/layers/02-bootstrap/credentials.tf) uses **one reader token in five namespaces**. Secret mappings select what gets synchronized. Anyone with the token inherits the [machine account’s project access](https://bitwarden.com/help/machine-accounts/).

| Current token | Access |
| --- | --- |
| `BWS_ACCESS_TOKEN` | Read provisioning credentials and the Cloudflare WAF token. Read and write the identity project. |
| `BWS_OPERATOR_ACCESS_TOKEN` | Read Tailscale OAuth, both DNS tokens and the identity project. The token reaches `tailscale`, `cert-manager`, `external-dns`, `external-dns-melanie` and `pocket-id`. |

**Planned separation.** Provisioning, networking and identity would use all three projects and machine accounts on [Secrets Manager Free](https://bitwarden.com/help/secrets-manager-plans/), which allows two users. Check capacity first. Separate readers require bootstrap and rotation changes. Networking would still share both DNS credentials. The identity reader could still read the Argo CD client secret.

Prioritize production. Use a separate test organization if available within free limits. A [second token for the same account](https://bitwarden.com/help/access-tokens/) retains its permissions. Defer live tests if isolation is unavailable.

## Rotate a credential

For routine rotation, verify the replacement before revoking the old credential. Revoke compromised credentials promptly.

| Credential | Change and verify |
| --- | --- |
| Operator reader | Update `BWS_OPERATOR_ACCESS_TOKEN` and increment `BWS_OPERATOR_ACCESS_TOKEN_REVISION`. Run Deploy. Confirm all five namespaces can sync. To roll back, restore the previous token with a new revision. |
| Provisioning | Update `BWS_ACCESS_TOKEN`. Verify provisioning reads and identity project access on the next approved run. |
| Tailscale operator OAuth | Update Bitwarden, wait for sync, then run `kubectl -n tailscale rollout restart deployment/operator`. Verify private Argo CD access. |
| DNS | Rotate one account at a time. Verify sync in cert-manager and its DNS namespace, restart the affected DNS controller and check records and certificate renewal. |
| Enrollment WAF | Replace its separate Bitwarden record value. [Restrict and verify access](pocket-id.md#administrator-enrollment) before release. |
| Pocket ID encryption key | Preserve the [matching key](pocket-id-encryption-key.md) for the lifetime of the database. Exclude it from routine rotation. |

## Node enrollment

The [node key](../.github/scripts/tailscale_enrollment.py) is single-use, expires after one hour and enrolls a durable node. [Deploy](../.github/workflows/deploy.yml) attempts revocation even after failure. Revoke it manually after local runs or failed cleanup.
