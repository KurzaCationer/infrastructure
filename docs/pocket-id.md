# Pocket ID

Use a private terminal at the deployed revision. Set [KUBECONFIG](access.md#kubeconfig-and-health) to one verified file. Sign in to `gh` with permission to dispatch and watch workflows on `main`. Keep local Argo CD admin access.

**Check the target.** `--repository` selects GitHub workflows and variables. It does not select the cluster. Pass `--kubeconfig PATH` explicitly if working with another installation. Check the API server, repository, state bucket and volume UID together.

## Administrator enrollment

The first visitor can claim the administrator account. Use a dedicated operator IP. Everyone sharing it can reach setup. [Deploy](../.github/workflows/deploy.yml) restricts the [login hostname](../argocd/charts/pocket-id/pocket-host.txt) before bootstrap and checks that the runner gets HTTP 403 on setup and discovery.

1. Confirm the claim is bound, the rollout is healthy and access is restricted. Keep the Cloudflare rule first and check for bypass rules.
2. **Choose one path.** For a new database, open [setup](https://auth.kurza.nl/signup/setup) from an allowed address and create the administrator. To preserve existing users, [restore first](#restore-to-a-cluster) and verify their sign-in. Do not initialize a second identity or release an empty database.
3. Confirm control of the administrator account. Run the release command below and type `release` for the verified claim. The workflow opens public access **before** it provisions SSO.

```bash
python3 scripts/restore-pocket-id.py --release-only
```

Add the operator to `argocd-admins`. Verify Argo CD SSO, denial for a nonmember and local admin login. No localhost callback is configured for CLI SSO.

Use `--restrict-only` to close access and clear approval, including after operator IP changes. If `release` opened access and approved the claim but `03-identity` failed partway through, rerun **Pocket ID enrollment** with `action=reconcile-identity` and the same `claim_uid` to finish SSO provisioning through Actions (without touching Cloudflare WAF or weakening deletion/drift guards). Reserve `--adopt-only` for a verified, already public installation lacking a managed rule and approval. Never adopt an empty or restored database.

## Recovery and upgrades

### Back up

Nightly at 02:00 UTC, [Backup Pocket ID](../.github/workflows/backup-pocket-id.yml) holds the `terraform-deploy` lock (when status is `enabled`), quiesces Pocket ID, checks SQLite integrity, user count, and `02-bootstrap`/`03-identity` state, encrypts with the offline `age` public recipient (`POCKET_BACKUP_AGE_RECIPIENT`), verifies the `age` header, and uploads to `s3://$BACKUP_BUCKET/pocket-id/`. [Check Pocket ID backup freshness](../.github/workflows/check-pocket-id-backup.yml) runs daily at 08:00 UTC and fails if the newest archive is missing, too small, or older than 26 hours. The private key stays strictly offline.

For an on-demand local passphrase-encrypted backup, install `age`, allow for a brief sign-in outage, and run from the repository root.

```bash
python3 scripts/backup-pocket-id.py
```

Keep the printed maintenance run ID. The script [pauses deployments](operations.md#pause-and-resume), suspends auto-sync for `infrastructure` and `pocket-id` and stops Pocket ID during capture. It encrypts the data, [matching key](pocket-id-encryption-key.md) and available Argo CD client secret under `~/pocket-id-backups/`. Store the passphrase separately. Keep the archive outside Git and the hosting project.

Confirm Pocket ID and both sync policies recovered. Check that the resume workflow succeeded.

### Verify recovery before maintenance

Before teardown, initialize the [bootstrap and identity backends](development.md#commands) for the **source** installation. Set `archive` to the encrypted file path. Use read access to both states.

```bash
python3 scripts/restore-pocket-id.py --verify-only "$archive"
# For automated backups encrypted to the offline age public recipient:
python3 scripts/restore-pocket-id.py --verify-only --identity /path/to/pocket-id-backup.agekey "$archive"
```

Expect a private `.verified.json` receipt beside the archive. This checks decryption, SQLite, file counts and identity records against state without touching Kubernetes. It cannot prove a live restore.

**Stop if verification fails.** Backup’s success banner alone is insufficient. Default restore rejects zero users and a leftover `.pocket-id-restore` directory even when the backup integrity check passes. Preserve the source while investigating.

### Restore to a cluster

Use a healthy, restricted target with a bound claim, Terraform, AWS access and space for the staged data alongside the current files. A different key also requires SSM write access on `/kurza-infrastructure/identity/pocket-id-encryption-key`. Preserve the current data before overwriting it.

```bash
python3 scripts/restore-pocket-id.py "$archive" --keep-restricted
```

1. Inspect the target, image, claim UID and key status. Type `restore` only for the intended volume. The script restricts public access before replacing files.
2. If identity state is missing, the script can import the restored admin group. Typing `replace` removes the untracked Argo CD client and interrupts SSO until release recreates it.
3. **Check identity before release.** When `aws ssm put-parameter` updates the encryption key, [restore](../scripts/restore-pocket-id.py) refreshes `02-bootstrap` state (`aws_ssm_parameter.pocket_id_encryption`) and confirms it matches the backup key. When Terraform already tracks both group and client, it verifies them against the archive, `03-identity` state and live Pocket ID and stops on any mismatch.
4. Verify the previous administrator can sign in from an allowed address. Follow [release and SSO checks](#administrator-enrollment). Take a new backup and verify it against the recovered states.

### Resume interrupted identity recovery

Check Actions and the [deployment marker](operations.md#deployment-switch). If the key and volume may disagree, keep Pocket ID stopped and auto-sync paused. Preserve `.pocket-id-restore`. Do not resume deployments yet.

If the volume and key are consistent, the restored database is running and only identity reconciliation failed, use the existing pause ID.

```bash
python3 scripts/restore-pocket-id.py --resume-identity --maintenance-run PAUSE_RUN_ID --keep-restricted
```

Confirm the target and type `resume`. This skips volume restore and archive comparison. Omit `--maintenance-run` only if no pause is active. If the claim is already approved, inspect public access and SSO instead. A failed release may have opened access.

## Troubleshooting

```bash
kubectl -n argocd get application pocket-id
kubectl -n pocket-id get externalsecret,pvc,pods,httproute
kubectl -n pocket-id rollout status deployment/pocket-id --timeout=300s
```

Check ExternalSecret sync, certificate readiness, route attachment and DNS. Expect HTTP 200 on [discovery](https://auth.kurza.nl/.well-known/openid-configuration) after release and 403 from outside the allowlist while restricted.

Before upgrades, verify a backup and retain the original state and client secret. A v3 SQLite migration needs GitHub release access and executable, writable `/app/cache`. Restore v2 data before rolling back to v2. Plan hostname changes separately because passkeys depend on the relying party domain.
