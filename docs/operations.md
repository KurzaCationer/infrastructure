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
3. Merge the reviewed rework into the original repository. Keep the four validation checks required. Retire the legacy variable-writing token. Never rerun an old deployment workflow.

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
