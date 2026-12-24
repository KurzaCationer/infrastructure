# Operations

Use GitHub Actions on `main`. For normal changes, check the [deployment switch](#deployment-switch). For local repairs, [pause deployments](#pause-and-resume) first. If the hosting project has disappeared, preserve state and review [what still exists](architecture.md#when-the-cluster-disappears) before acting.

## Cutover

**Schedule an outage.** The original cluster and the rework share production names and state keys. The [old Argo CD root](https://github.com/KurzaCationer/infrastructure/blob/c8a281d98b1deb2172f6794be3fb53ad707e4ab3/terraform/bootstrap/charts/argocd-root/templates/application.yaml) follows `main` even with Terraform disabled. A capacity check cannot guarantee a replacement node. Reverting Git cannot restore deleted data.

### Before replacing the old installation

For an empty project with no previous installation, go to [Install](#install). Otherwise, freeze infrastructure and application changes. Record the deployed revision, retain S3 version history and verify [setup](setup.md), console access, capacity and a passing validation run. The old procedures below refer to `c8a281d`. Use the tools from the actual deployed revision if it differs.

Choose the Pocket ID outcome **before teardown**.

| Outcome | On the original installation | After installing the rework |
| --- | --- | --- |
| Preserve existing accounts | Use the [old backup and verification tools](https://github.com/KurzaCationer/infrastructure/blob/c8a281d98b1deb2172f6794be3fb53ad707e4ab3/docs/pocket-id.md#verify-recovery-before-maintenance) against the original states. Retain the encrypted archive, receipt and separate passphrase. | [Restore under restriction](pocket-id.md#restore-to-a-cluster) before first release. Verify an existing login. |
| Start fresh | Decide whether to retain a verified fallback copy or intentionally retire the old data. | [Create the first administrator](pocket-id.md#administrator-enrollment) from an approved IP, then release. |

1. **Stop if any required backup failed verification.** While the old revision is still on `main`, follow its [Terraform Destroy procedure](https://github.com/KurzaCationer/infrastructure/blob/c8a281d98b1deb2172f6794be3fb53ad707e4ab3/docs/operations.md#destroy). Keep `INFRASTRUCTURE_VARIABLE_TOKEN`, the state bucket, tailnet and Pocket ID API available.
2. Confirm all three states have no managed instances. Check volumes, retained DNS and WAF rules, tailnet backends and queued workflows. **Do not publish while the old root can still reconcile.**
3. Merge the reviewed rework into the original repository. Require only [CI Required](development.md#validation-on-a-stacked-pr-gh-stack) from GitHub Actions on `main`. Retire the legacy variable-writing token. Never rerun an old deployment workflow.

### Install

1. Confirm [setup](setup.md) and empty Terraform states. Dispatch [Deploy](../.github/workflows/deploy.yml) manually. Select `rebuild_image` only if a new billable ARM snapshot is needed. A failed build can leave builder resources behind.
2. Expect a bound claim, healthy Pocket ID and HTTP 403 from the runner on setup and discovery. [Fetch the new kubeconfig](access.md#kubeconfig-and-health). Verify the target and local Argo CD login before continuing.
3. Follow the selected account path above. For a first installation, use fresh enrollment. Never release an unclaimed database.
4. Verify SSO, local administrator login, nonmember denial, [cluster health](access.md#kubeconfig-and-health), [private access](access.md#rebuild-verification) and [ingress](#application-ingress). Confirm a new backup verifies against the recovered states.

If provisioning stops, check the marker and failed step. Preserve state, backups and any allocated resources. Resolve the cause before a fresh dispatch.

## Deployment switch

The [lifecycle script](../.github/scripts/lifecycle.py) reads `cluster/deployment-status` in S3 under a shared Actions lock. Use a new manual dispatch for retries. Stale requests, invalid markers and read errors stop the run.

| Marker | Next action |
| --- | --- |
| Missing or `disabled` | Pushes skip deployment. Install manually with empty states. |
| `installing` | Retry Deploy manually or destroy partial resources. Rebuilding an image requires empty states. |
| `enabled` | Selected pushes reconcile infrastructure. SSO waits for claim approval. |
| `maintenance:<run>:<claim>` | Use the matching pause ID and claim. A qualifying push adds `:pending`. |
| `destroying` | Repair the failed dependency and dispatch Destroy again. |

### Pause and resume

[Backup and restore](pocket-id.md#recovery-and-upgrades) manage their own pauses. For other local work on an enabled installation, get the bound claim UID.

```bash
kubectl -n pocket-id get pvc pocket-id-data -o jsonpath='{.metadata.uid}'
```

1. Run **Pocket ID enrollment** with `action=pause` and that `claim_uid`. Save the successful run ID.
2. Coordinate GitOps and local changes separately. The pause blocks Deploy and Destroy. Argo CD still follows Git.
3. Verify the claim, key, workload and sync policies. Dispatch **Deploy** with `maintenance_run` set to the pause ID and image rebuilding off.

Pauses never expire. Check Actions and the marker after interruption. Resume sets `enabled` first and reconciles only if a push is pending. If reconciliation fails, correct the cause and dispatch a normal Deploy.

## Application ingress

Check both DNS controllers, the [account labels](architecture.md#public-traffic), certificates and all seven Gateway listeners. Confirm proxied HTTPS and HTTP redirects, and verify direct origin access is blocked outside Cloudflare ranges. Inspect retained A, AAAA and ownership TXT records before retiring a route.

The portfolio maintainer verifies the public website. Its [route](https://github.com/tenchi-of-darkness/showcase-portfolio/blob/deploy/production/kubernetes/frontend-httproute.yaml) requests the apex and `www` while naming the apex listener. Check Gateway attachment if the maintainer reports a hostname failure.

## Planned maintenance

[Saved-plan checks](../.github/scripts/terraform_apply.py) block deletion or replacement of protected servers, the Pocket ID namespace, generated keys, admin group, OIDC client and client secret. Established deployments also block unexpected creation. For intentional replacement, freeze changes, verify recovery and [review a private plan](development.md#review-a-private-plan).

If emergency state is reported, stop retries. Inspect S3 versions and actual resources privately. Runner files disappear after the job. Recover verified state or import surviving resources before proceeding. Never publish state or plans as artifacts.

## Destroy

This section applies to the **rework**. Save all required data and [verify Pocket ID recovery](pocket-id.md#verify-recovery-before-maintenance). [Destroy](../.github/workflows/destroy.yml) can remove the volume and encryption key.

Dispatch with `confirmation=destroy` and either `recovery=verified` for a checked backup or `recovery=retire` for deliberate loss. The workflow trusts your assertion. Never submit the archive or passphrase.

Preflight checks populated layers before setting `destroying`. Identity needs the public Pocket ID API. Never expose an unclaimed installation to unblock teardown. Keep Tailscale running until private ingress cleanup finishes.

Cleanup removes identity, runs [cleanup_bootstrap.py](../.github/scripts/cleanup_bootstrap.py) to delete the root `Application` and Tailscale ingress resources, then removes bootstrap and cluster in order. Repair interruptions and dispatch again. Expect `disabled` only after success. Verify remaining volumes, snapshots, DNS, WAF rules and tailnet devices. Keep S3 history.

## Sudden project loss (Full rebuild)

Use this runbook only when the hosting project has disappeared and the old Kubernetes and Pocket ID APIs are permanently gone while S3 state and backups survive. For a live cluster, use [Destroy](#destroy).

1. **Verify recovery offline first.** Download the newest encrypted archive from `BACKUP_BUCKET` (under `pocket-id/`) and confirm it decrypts cleanly with your offline `age` private key against the surviving `02-bootstrap` and `03-identity` states (`scripts/restore-pocket-id.py --verify-only --identity /path/to/pocket-id-backup.agekey <archive>`). Stop if verification fails.
2. **Reset stale state.** Dispatch [Disaster recovery state reset](../.github/workflows/disaster-recovery-reset.yml) manually on `main` with `confirmation=reset-dead-cluster` and `recovery=verified`. Under the shared `terraform-deploy` lock, the workflow:
   - Requires S3 state bucket versioning to be `Enabled`.
   - Connects to the tailnet and refuses to run if the recorded Kubernetes API responds (including HTTP 401/403).
   - Copies all present state objects and `cluster/deployment-status` to `archive/<utc>/` and verifies each copy with SHA-256.
   - Replaces present `.tfstate` files with empty valid Terraform v4 states and sets `cluster/deployment-status` to `disabled`.
3. **Inspect surviving external side effects.** Work through the checklist printed in the workflow summary:
   - **AWS SSM Parameter Store**: inspect `/kurza-infrastructure/identity/` for orphan generated parameters (`pocket-id-encryption-key`, `pocket-id-provisioning-api-key`, `argocd-pocket-id-client-secret`) before a fresh `Deploy`. `02-bootstrap` and `03-identity` create them with `overwrite = true`.
   - **Tailscale**: remove stale `tag:kurza-cluster` node devices and `tag:kurza-k8s-proxy` proxy devices; check `svc:argocd` for stale backends or approvals.
   - **Cloudflare**: review retained DNS records for both accounts (`kurza.nl`, `dylannas.nl`, `melanievandegraaf.nl`) and verify the Pocket ID enrollment WAF rule.
   - **Hetzner**: confirm the old project, server and volumes are gone and check CAX21 capacity and Leap Micro ARM snapshot availability in `nbg1`.
4. **Rebuild the cluster.** Dispatch [Deploy](../.github/workflows/deploy.yml) manually on `main`. Leave `rebuild_image` off unless a new ARM snapshot is needed. Expect a bound claim, healthy Pocket ID and HTTP 403 on setup and discovery.
5. **Restore Shared sign-in.** [Fetch the new kubeconfig](access.md#kubeconfig-and-health) and run:

```bash
python3 scripts/restore-pocket-id.py --identity /path/to/pocket-id-backup.agekey <archive.tar.gz.age> --keep-restricted
```

   When `aws ssm put-parameter` updates the encryption key, the script refreshes `02-bootstrap` state (`aws_ssm_parameter.pocket_id_encryption`) and verifies it matches the backup key. When `03-identity` already tracks both `argocd_admins` and `argocd`, the script verifies them against the archive, state and live Pocket ID rather than skipping silently.
6. **Release and verify.** Verify the previous administrator can sign in from an allowed address, run `python3 scripts/restore-pocket-id.py --release-only` to release public access and provision SSO, then confirm [cluster health](access.md#kubeconfig-and-health), [ingress](#application-ingress) and a fresh verified backup.

## Recovery rehearsal (sudden loss)

Run sudden-loss **Recovery rehearsals** against the isolated `recovery-test` environment (`kurza.click`: `auth.kurza.click`, `test.kurza.click`, `svc:argocd-rebuild`) via [Recovery test](../.github/workflows/recovery-test.yml) while production keeps serving traffic. See [ADR 0006](adr/0006-isolate-recovery-rehearsals.md) and [setup](setup.md#4-set-github-actions-inputs).

### Single-script runner (recommended)

```bash
python3 scripts/run-recovery-test.py --dry-run
python3 scripts/run-recovery-test.py
# Non-interactive / agent-friendly mode (saves checkpoint and exits 42 at operator pauses):
python3 scripts/run-recovery-test.py --yes --pause-exit
# Resume after a failure, Ctrl-C, or --pause-exit (never auto-destroys):
python3 scripts/run-recovery-test.py --resume <run-id>
# Opt-in post-destroy cleanup of isolated recovery-test leftovers (followed by re-audit):
python3 scripts/run-recovery-test.py --resume <run-id> --cleanup-leftovers
```

[run-recovery-test.py](../scripts/run-recovery-test.py) orchestrates the full sequence below from a single pushed ref (with `--ref` to override), takes one upfront confirmation, runs the `radar.iodev.org/cloud-status` `cax21` availability check before provisioning and server deletion, pauses only for browser passkey/SSO checks and manual WAF/`svc:argocd` spot-checks, saves checkpoints and reports under `~/pocket-id-backups/rehearsal-runs/<run-id>/`, and prints a ready-to-paste RTO snippet for [platform.md](platform.md#how-to-measure-recovery).

### Manual step reference

1. **Install rehearsal platform.** Dispatch **Recovery test** with `action=deploy` (default `location=auto` tries `cax21` in `nbg1` → `fsn1` → `hel1` on capacity failures only while cluster state stays empty). Verify Argo CD sync, SSO, TLS, proxied HTTPS on `test.kurza.click`, origin restrictions, and WAF denial.
2. **Enroll test passkey and back up.** Enroll a test passkey on `auth.kurza.click`, run **Recovery test** with `action=backup`, and verify the archive offline against the rehearsal states and `~/pocket-id-backups/recovery-test.agekey`.
3. **Simulate sudden loss.** Delete only the rehearsal Hetzner server directly (leaving test S3 state, backups, SSM, DNS, WAF, and tailnet records intact) and confirm the rehearsal Kubernetes API is unreachable.
4. **Start recovery clock (`T0`).** Verify the backup offline, dispatch **Recovery test** with `action=reset-dead-cluster`, `confirmation=reset-dead-cluster`, `recovery=verified`, then dispatch `action=deploy`. Fetch the rehearsal kubeconfig to an explicit path (`--kubeconfig`), run `scripts/restore-pocket-id.py --keep-restricted`, verify passkey login, and release with `--release-only`.
5. **Stop recovery clock (`T1`).** Confirm the existing test passkey signs in to `auth.kurza.click` and Argo CD SSO, `test.kurza.click` returns `recovery-test-probe-ok` over proxied HTTPS, and a fresh rehearsal backup succeeds. Record `T0`→`T1` (wall-clock total and operator wait time) and update the RTO target in [platform.md](platform.md#how-to-measure-recovery).
6. **Confirm isolation and clean up.** Confirm production DNS, WAF, `svc:argocd` backends, state, and availability are unchanged. Dispatch **Recovery test** with `action=destroy`, `confirmation=destroy`, `recovery=verified`, and confirm zero leftover rehearsal servers, volumes, DNS/TXT records, WAF rule, or tailnet devices/services.
