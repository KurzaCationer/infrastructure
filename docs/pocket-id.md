# Pocket ID

Pocket ID is served at `https://auth.kurza.nl`. Cloudflare must use **Full
(strict)**; disable Rocket Loader and interactive challenges on OIDC endpoints.

## Administrator enrollment

The first visitor can claim the administrator account. Configure the
[Actions settings](setup.md) before deploying. Use a dedicated, stable egress
IP for each protocol you use. Everyone sharing an allowed IP can reach setup.
Keep local Argo CD admin access.

On a fresh install **Deploy** creates or re-enables the first Cloudflare
custom block rule (`kurza_pocket_id_enrollment`) before bootstrap. It covers
the entire hostname except for addresses in `POCKET_OPERATOR_IP`. Enter one
public address per line in the same secret. Include both your IPv4 and IPv6
addresses if your browser can use either. Blank lines and duplicates are
ignored. A CIDR range or invalid line stops the update. Identity provisioning waits
for approval. Keep DNS proxied, the origin restricted to Cloudflare and the
rule first. Remove any conflicting allow or bypass policies.

1. Deploy checks the bound PVC, rollout and application health. The GitHub runner must receive HTTP 403 for
   `/setup` and `/.well-known/openid-configuration` while access is restricted.
2. On a new installation, open `https://auth.kurza.nl/setup` from an allowed
   address. Create the administrator account and choose your sign-in method.
   A recovery passkey on a separate device is optional.
3. When you want to open public access, run the following command and confirm
   in the terminal. The script reads the claim UID and runs the enrollment
   workflow. The workflow checks the claim and deployment, disables the rule,
   records approval and runs discovery and identity provisioning.

```sh
python3 scripts/restore-pocket-id.py --release-only
```

For an existing public installation without a managed rule or approval,
use `--adopt-only` instead. Never adopt an empty or restored database.
Use `--restrict-only` to block public access and clear approval, including
after changing `POCKET_OPERATOR_IP`. These commands leave volume data alone.
A normal restore handles restriction and release in the same terminal.

Add your account to **argocd-admins** in Pocket ID, then choose **Log in via
Pocket ID** at `https://argocd.<your-tailnet>.ts.net`.
Other users have no default Argo CD permissions. CLI SSO has no localhost
callback configured; retain local Argo CD admin access.

Rehearse on an isolated disposable installation with an empty claim and a
dedicated test hostname configured consistently for TLS, routing, Pocket ID,
discovery and the WAF script. Use a separate test zone, rule reference and
credentials. The checked-in workflow targets production.
Interrupt setup before release, restart the pod and repeat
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

Check the root Application and the pocket-id Application Helm values if a Bitwarden UUID is missing. Keep the existing keys.

## Recovery and upgrades

Scheduled Pocket ID backups are not configured yet. Before maintenance,
upgrades or teardown, take a verified encrypted backup off cluster with
[backup-pocket-id.py](../scripts/backup-pocket-id.py):

```sh
python3 scripts/backup-pocket-id.py
```

Requires Python 3.12 or later, `kubectl`, `age`, an authenticated `gh` with workflow access and tailnet access (kubeconfig is fetched
automatically if missing). The script pauses both Argo CD self-heal layers
(`infrastructure` and `pocket-id`), scales Pocket ID to `0`, captures the full
`/app/data` directory from a read-only `1000:1000` helper pod, resumes Pocket
ID even if copying fails, bundles the [matching encryption key](pocket-id-encryption-key.md)
and Argo CD OIDC secret with integrity metadata, encrypts to
`~/pocket-id-backups/` (refusing paths inside Git), and round-trip verifies
decryption, SHA-256 checksums and SQLite `PRAGMA integrity_check`.

### Deployment pause

Backup and restore dispatch a [maintenance pause](operations.md#pause-and-resume) for the selected PVC before modifying workloads. Use `--repository OWNER/REPO` for a different installation. Keep the pause run ID printed in the terminal. Successful completion resumes deployments and reconciles any pending pushes. A failed or interrupted operation leaves the pause in place. Check Actions before retrying, including when a network problem interrupted the terminal.

After a failed backup, check that Pocket ID and both sync policies recovered before resuming via **Deploy** with the pause ID. For an interrupted restore, verify the key and volume first. If only identity work remains, use the existing pause as described below. An enrollment workflow may have opened access before a later SSO failure. Check the actual WAF and approval before retrying. Use `restrict` with the matching claim and pause ID if needed.

### Verify recovery before maintenance

Save the passphrase separately. Keep the archive, verification receipt and
credentials outside Git. Set `archive` to the encrypted file printed above.
With initialized bootstrap and identity Terraform backends and read access
to both states, run the isolated check.

```sh
python3 scripts/restore-pocket-id.py --verify-only "$archive"
```

This decrypts and extracts into temporary storage, verifies SQLite integrity
and file counts, and compares the encryption key, Bitwarden reference,
administrator group and OIDC secret with the two states in memory. It saves
a timestamped checksum receipt beside the archive after cleanup. It does
not contact Kubernetes or dispatch workflows. Check normal Pocket ID and
Argo CD sign-in after the backup.

### Restore to a cluster

Use [restore-pocket-id.py](../scripts/restore-pocket-id.py) with `kubectl`,
`age`, an authenticated `gh` with workflow access, Terraform and AWS
credentials. The matching enrollment workflow must be on `main`. A rebuilt
cluster with a different key also needs `bws` and Bitwarden write access.
The PVC needs space for the compressed archive and extracted copy alongside
the current files.

```sh
python3 scripts/restore-pocket-id.py "$archive"
```

Review the target and type `restore` in the terminal. The script runs
`restrict` and waits for Cloudflare rule verification and HTTP 403 checks
from the GitHub runner. It pauses Argo CD and Pocket ID, stages and checks
the archive, then replaces the files. A failed move triggers rollback.
If the script cannot confirm the volume and key are consistent, it leaves
Pocket ID stopped and auto-sync paused. Preserve `.pocket-id-restore` and
inspect the claim and key before attempting recovery.

A key mismatch updates the Bitwarden record and waits for operator resync.
On a rebuild with missing identity state, the script can import
`argocd-admins` and delete a stale Argo CD client for Terraform to recreate.
Keep the original identity state and client secret whenever possible.

After health and identity checks, answer **yes** to reopen public access
or press Enter to stay restricted. You decide which sign-in checks to run.
Use `--release` or `--keep-restricted` to choose in advance. The `--yes` flag
only skips the overwrite prompt. Use `--release-only` to release later
without repeating the restore.

### Resume interrupted identity recovery

If the volume restore succeeded but identity reconciliation stopped, keep
Pocket ID restricted. Confirm the target cluster and restored database before
running this command. It uses the running database and does not check the
group ID against an archive or restore the volume or encryption key again.

```sh
python3 scripts/restore-pocket-id.py --resume-identity --maintenance-run PAUSE_RUN_ID
```

Omit `--maintenance-run` only if no session is active. Check the kubeconfig and claim UID, then type `resume`. The script refuses
an already approved claim, reapplies the restriction and checks Pocket ID
health. It imports the missing administrator group through a private port
forward before offering to remove an untracked Argo CD client.

Keep local Argo CD admin access. Typing `replace` removes the client and
interrupts SSO until release provisions a new secret. The script rechecks
Terraform state and the client after confirmation. Avoid concurrent identity
changes during recovery. Use `--keep-restricted` to defer release.

### Upgrade precautions

Deleting the namespace or PVC can delete live data. Retired resources require
manual removal.

Before syncing v3, take a consistent offline backup of the v2 data volume
and confirm the matching encryption key is recoverable. The SQLite upgrade
needs GitHub release access and an executable, writable `/app/cache`.
To roll back, restore the v2 backup before starting the old image.
Wait for v3 to serve requests before running the identity layer with
`irashack/pocketid` 4.x, which uses the new `/api/admin` endpoints.

Retain the identity state and Bitwarden client-secret record. Pocket ID cannot
return an existing OIDC client secret.

Keep a working local Argo CD admin session during upgrades and recovery.

## Hostname changes

Choose the relying party hostname before registering passkeys. The [hostname file](../argocd/charts/pocket-id/pocket-host.txt) supplies the route, application URL, WAF rule, probes and identity endpoint. Keep it covered by the Gateway listener, DNS filters and certificate. A hostname change requires a migration plan for passkeys and the old WAF rule.
