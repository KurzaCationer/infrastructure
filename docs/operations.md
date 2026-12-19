# Operations

## Cutover

This installation reuses the same production hostnames, tailnet services and Terraform state keys. Replacing the content of main can trigger the original Argo CD root even before the first new workflow runs.

1. Complete [setup](setup.md), review a clean [validation run](development.md), check Hetzner capacity and verify console access. Plan downtime. The project has no redundant node and a new allocation can fail.
2. While the old repository is still in place, use its existing teardown process. Decide separately whether to retain a verified backup and matching key or permanently retire the data. Keep the old source revision and S3 version history. Verify all three states have no managed instances, check volumes and Tailscale service backends, and inspect retained Cloudflare records and WAF rules.
3. Only after retirement, switch the original repository to the new tree. Keep the repository URL, main branch and four protected check names. Ensure old workflow runs are no longer pending. Retire the legacy variable-writing token after cutover and never rerun legacy workflows.
4. Dispatch **Deploy** on main. Choose **rebuild_image** only if a new snapshot is needed. The default reuses the latest matching Leap Micro ARM snapshot. Building consumes billable resources. Check Hetzner for leftover builders after a failure.
5. Deploy requires a bound volume, healthy Pocket ID rollout, internal health check and HTTP 403 on setup and discovery before deferring identity. From the approved operator address, [claim Pocket ID and release it](pocket-id.md#administrator-enrollment). Release provisions SSO. Add the operator to argocd-admins and verify SSO, local administrator login and denial for a nonmember.
6. Run [cluster health checks](access.md), verify both DNS controllers, certificates and all seven Gateway listeners. Check public HTTPS for the identity and portfolio hosts, HTTP redirects, denial of direct-origin traffic and private SSH/API access on IPv4 and IPv6. Verify large responses over Tailscale after reboot.

## Deployment switch

The shared workflow lock serializes deployment, enrollment and destruction. The S3 object `cluster/deployment-status` records four lifecycle states and a temporary maintenance pause.

| Value | Behavior |
| --- | --- |
| Missing or disabled | Pushes skip deployment. Manual installation checks all three states are empty. |
| installing | A manual installation started. Retry manually or destroy partial resources. Rebuilding an image requires empty states. |
| enabled | Infrastructure pushes and manual runs reconcile cluster, bootstrap and identity in order. An unclaimed database keeps SSO deferred until release. |
| destroying | Deployment and enrollment stay blocked. Dispatch Destroy again to resume cleanup. |
| `maintenance:<run>:<claim>` | Deploy and Destroy are blocked. Only matching recovery requests can restrict or release the claim. An infrastructure push adds `:pending` for reconciliation on resume. |

Invalid values and access errors stop the run. A successful manual installation enables pushes before administrator enrollment. For any manual retry, start a new dispatch on main. Deploy and Destroy reject requests that predate the current marker. A push retry reads the live switch again. The optional ARM build runs separately after empty-state checks. Deployment uses the same commit and repeats the checks.

### Pause and resume

The [backup and restore commands](pocket-id.md#recovery-and-upgrades) handle the pause automatically. For other local maintenance, dispatch **Pocket ID enrollment** with action `pause` and the current bound PVC UID. Wait for success and keep the pause run ID from the workflow summary. The ID identifies the session. GitHub workflow permissions control access.

During a pause, avoid simultaneous local changes. Argo CD still follows main independently. Coordinate GitOps changes separately. Backup and restore pause automated sync for the root and Pocket ID while performing volume maintenance.

After confirming the volume, key, application and sync settings are safe, dispatch **Deploy** with `maintenance_run` set to the pause run ID. Leave image rebuilding off. This restores automatic deployment. Pending infrastructure pushes trigger one reconciliation of current main. With no pending push the workflow only resumes the switch. If reconciliation fails after the switch resumes, dispatch a normal Deploy after correcting the failure.

If the terminal or workflow was interrupted, first inspect the Actions run and the live marker. Pauses never expire automatically. Never resume while another operator is working. If recovery is incomplete, follow the [identity recovery procedure](pocket-id.md#resume-interrupted-identity-recovery).

## Application ingress

Use Cloudflare Full (strict), Universal SSL and proxied DNS. Give each DNS token Zone Read and DNS Edit only for its zones. Keep the WAF token separate. The [zone configuration](../argocd/charts/public-ingress/values.yaml) lists both Bitwarden references. The shared Gateway allows routes only from namespaces carrying the corresponding public-ingress label.

| Zones | ExternalDNS namespace | TXT owner | Route label set to true |
| --- | --- | --- | --- |
| kurza.nl, dylannas.nl | external-dns | kurza-infrastructure | infrastructure.kurza.nl/public-dns |
| melanievandegraaf.nl | external-dns-melanie | tenchi-infrastructure | infrastructure.melanievandegraaf.nl/public-dns |

ExternalDNS retains retired records. Inspect A, AAAA and ownership TXT records before removing them. Keep [firewall ranges](../terraform/layers/01-cluster/cloudflare.tf) aligned with Cloudflare. Check that the direct origin rejects public 80 and 443 from outside the proxy ranges.

The [portfolio route](https://github.com/tenchi-of-darkness/showcase-portfolio/blob/2a4baf50c3e5df30f91c36a03943e2d88bc06094/kubernetes/frontend-httproute.yaml) requests both the apex and www but names only the apex listener. Check both hosts separately. For www, the portfolio source should reference the wildcard listener as well or omit sectionName to allow matching both listeners. The portfolio deployment branch is maintained separately.

## Planned maintenance

Routine Terraform operations inspect the saved plan and block deletion or replacement of servers, the Pocket ID namespace, generated keys, the administrator group and OIDC client and secret. Established deployments also reject creation of protected objects, including after state loss. Installation and explicit identity enrollment permit initial creation. Protected deletions detected during refresh stop the apply. Recover the original state or import the [matching encryption key](pocket-id-encryption-key.md) before retrying. Jobs apply the same inspected plan and suppress provider output. Unknown plans fail closed. For an intentional replacement, freeze changes, verify off-cluster recovery, keep independent access available and inspect a private local plan using the [development guide](development.md#commands). Reconcile with Deploy after recovery.

If Terraform reports emergency state on a hosted runner, stop retries. Inspect S3 versions and actual resources privately. Runner-local files disappear after the job. Reconstruct missing state from verified versions and imports before resuming. Never publish state, plans or diagnostic logs as artifacts.

The image workflow builds ARM only. The same script accepts `arm`, `x86` or `both` with Packer 1.16+ in the 1.x series and HCLOUD_TOKEN. Change the build argument and server type together when moving architectures. Building a new snapshot does not upgrade the running node.

## Destroy

Dispatch **Destroy** on main. Type `destroy` and either `verified` for a verified encrypted backup with its matching key or `retire` for intentional loss. This confirmation is an operator assertion. The workflow never receives the archive or passphrase.

For an enabled installation, Destroy checks that server and protected bootstrap state are present. It checks access to all populated layers before setting destroying. Identity needs the public Pocket ID API while its state contains resources. Resolve access problems before proceeding. If the WAF is restricting a claimed installation, first verify ownership and health, then use the normal release procedure. Never release an unclaimed installation to unblock teardown. If already destroying, repair the service and its intended access directly under operator supervision before a fresh Destroy dispatch. Preserve state, the backup and the key throughout. Cleanup removes identity, bootstrap and cluster in order. Bootstrap teardown can remove the database volume and encryption key. Keep the Tailscale operator available until private ingress cleanup finishes.

After interruption, fix the failing dependency and dispatch Destroy again. Empty layers are skipped. The marker becomes disabled only after successful teardown. Never discard Terraform state to bypass a failed check. Verify residual snapshots, volumes, DNS, WAF rules and tailnet devices independently. S3 history and snapshots survive the workflow.
