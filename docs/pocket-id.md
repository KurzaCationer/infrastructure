# Pocket ID

Pocket ID is served at `https://auth.kurza.nl`. Cloudflare must use **Full
(strict)**; disable Rocket Loader and interactive challenges on OIDC endpoints.

## Administrator enrollment

The first visitor can claim the administrator account. Configure the
[Actions settings](setup.md) before deploying. Use a dedicated, stable egress
IP for each protocol you use. Everyone sharing an allowed IP can reach setup.
Keep local Argo CD admin access.

On a fresh install **Terraform Apply** creates or re-enables the first Cloudflare
custom block rule (`kurza_pocket_id_enrollment`) before bootstrap. It covers
the entire hostname except for addresses in `POCKET_OPERATOR_IP`. Enter one
public address per line in the same secret. Include both your IPv4 and IPv6
addresses if your browser can use either. Blank lines and duplicates are
ignored. A CIDR range or invalid line stops the update. Identity provisioning waits
for approval. Keep DNS proxied, the origin restricted to Cloudflare and the
rule first. Remove any conflicting allow or bypass policies.

1. The identity job expects HTTP 403 from the GitHub runner while enrollment
   is pending. From an unrelated network, confirm both `/setup` and
   `/.well-known/openid-configuration` are blocked. Stop if either is reachable.
2. As the operator, open `https://auth.kurza.nl/setup` with valid TLS. On a
   restore, sign in with the expected account. Unexpected setup on a restore
   or an unknown administrator on a new install requires investigation.
3. Confirm the administrator's username, email and privileges. Register a
   primary passkey and a recovery passkey on a separate device. Test each in
   a fresh browser session and verify both sign in as the expected admin.
   If interrupted, leave the restriction in place and resume from step 1.
4. As the designated operator, open **Actions → Pocket ID Enrollment → Run
   workflow** on `main`. Choose `release`, paste the current claim UID from
   the deferred job summary or the command below, and type
   `verified-both-passkeys`. This is a personal attestation. Actions checks
   the claim and deployment, disables the rule, records approval on the claim
   and runs public discovery and identity provisioning. Verify browser login.

```sh
kubectl -n pocket-id get pvc pocket-id-data -o jsonpath='{.metadata.uid}'
```

**Existing initialized installations** stay public. Without a managed rule
or approval, bootstrap pauses. Verify administrator ownership and both
passkeys, then use `adopt` with the same UID and confirmation. Rerun the
paused Terraform Apply. Never adopt an empty or restored database.

**Before recovery**, run `restrict` and verify step 1 before touching the
volume, even if you intend to reuse the claim. This enables the rule and
clears approval. Repeat enrollment checks and release using a new dispatch.
If your address changes, update `POCKET_OPERATOR_IP` and run `restrict` again.
Actions cannot detect out-of-band storage changes between runs. The approval
annotation alone cannot block HTTP traffic.

If release fails, inspect the rule and claim before retrying. If ownership
or approval is uncertain, run `restrict` immediately and repeat the checks.
If approval succeeded but discovery or provisioning failed, rerun **Terraform
Apply** after correcting the failure.

Add your account to **argocd-admins** in Pocket ID, then choose **Log in via
Pocket ID** at `https://argocd.<your-tailnet>.ts.net`.
Other users have no default Argo CD permissions. CLI SSO has no localhost
callback configured; retain local Argo CD admin access.

Rehearse on an isolated disposable installation with an empty claim and a
dedicated test hostname configured consistently for TLS, routing, Pocket ID,
discovery and the WAF script. Use a separate test zone, rule reference and
credentials. The checked-in workflow targets production.
Interrupt setup before adding the second passkey, restart the pod and repeat
the unrelated-client checks. Confirm identity provisioning defers, then finish
enrollment and verify discovery, login, admin SSO and denial of Argo CD
permissions to a non-member. Never reset a production database for this test.

## Troubleshooting

With the [cluster kubeconfig](access.md):

```sh
kubectl -n argocd get application pocket-id
kubectl -n pocket-id get bitwardensecret,pvc,pods,httproute
kubectl -n pocket-id rollout status deployment/pocket-id --timeout=300s
curl --fail https://auth.kurza.nl/.well-known/openid-configuration
```

For deployment timeouts, check Bitwarden project permissions, PVC binding,
certificates, Gateway/HTTPRoute status and Cloudflare DNS before rerunning.

If operator logs show `set-by-bootstrap`, verify the Application source contains
the generated UUID patches, terminate the stale Argo CD operation and sync the
current source. Keep the existing keys.

## Recovery and upgrades

Automated Pocket ID backups are not configured. Back up the database and its
[matching encryption key](pocket-id-encryption-key.md) together. Deleting the
namespace or PVC can delete the data. Retired resources require manual removal.

Before syncing v3, take a consistent offline backup of the v2 data volume
and confirm the matching encryption key is recoverable. The SQLite upgrade
needs GitHub release access and an executable, writable `/app/cache`.
To roll back, restore the v2 backup before starting the old image.
Wait for v3 to serve requests before running the identity layer with
`irashack/pocketid` 4.x, which uses the new `/api/admin` endpoints.

Retain the identity state and Bitwarden client-secret record. Pocket ID cannot
return an existing OIDC client secret.

Verify API provisioning, passkey enrollment and browser sign-in after upgrades;
keep a working local Argo CD admin session.

## Hostname changes

Passkeys are tied to the Pocket ID hostname. Choose it before enrolling users.
A hostname change must update the workload's `APP_URL` and HTTPRoute, the bootstrap
`pocket_id` output, the workflow discovery check, the ingress validation check,
and public DNS/TLS configuration.

[Resource ownership](architecture.md) · [Teardown](operations.md#destroy)
