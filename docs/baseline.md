# What the current installation depends on

Reviewed [c8a281d](https://github.com/KurzaCationer/infrastructure/tree/c8a281d98b1deb2172f6794be3fb53ad707e4ab3) on 19 December 2026. This describes the source and its tests. The live configuration may differ.

## From an empty project to the first login

1. An operator sets up S3 and GitHub OIDC, a Hetzner project, Bitwarden projects and machine accounts, tailnet policy and federation, Cloudflare and repository settings. These dependencies live outside Terraform.
2. `hcloud-init.yml` builds Leap Micro snapshots, writes `HCLOUD_INITIALIZED` using a separate GitHub token and triggers deployment. The verified image bundle includes a second, legacy MicroOS template. The default workflow builds both CPU architectures even though the default node is ARM.
3. `terraform/cluster` provisions one schedulable k3s control plane, normally a CAX21 in Nuremberg. Cloud-init enrolls Tailscale before SSH. Runner and node use separate federated identities. The module still takes an SSH key pair. The cluster state exports the admin kubeconfig, node hostname and public IP.
4. Before bootstrap, Actions checks the Pocket ID volume and restricts public access with a Cloudflare WAF rule. `terraform/bootstrap` reads cluster state, creates namespaces and credentials, generates two Pocket ID secrets, installs Bitwarden, Tailscale and Argo CD, then installs a root Application.
5. The root Helm chart patches child Applications. Those children patch the DNS target and Bitwarden references, then enable Pocket ID sync. Argo CD follows the infrastructure repository on main. The external portfolio follows its own deploy/production branch.
6. An operator claims Pocket ID from an allowed IP. Release checks the claim UID, disables the restriction and records approval on the claim. The identity layer calls the public API, creates an administrator group and a confidential PKCE client, stores its secret and writes one key in the Helm-managed Argo CD ConfigMap. An operator still assigns group membership.
7. Teardown preflights populated states and changes the lifecycle flag to destroying. Identity, bootstrap and cluster are removed in reverse order. Helm runs a cleanup Job while the Tailscale operator is available. The bucket, snapshots and retained DNS records have independent lifetimes.

## Where the complexity comes from

| Evidence in the source | Consequence for a rebuild |
| --- | --- |
| The image directory accounts for 2,752 of 12,254 tracked lines. It includes upstream templates, signing keys and integrity checks. | Decide whether a custom image is needed before taking on the verification bundle. If retained, keep the complete upstream bundle intact. |
| The installed kube-hetzner 3.3.0 module still lists five Gateway CRDs and requires experimental opt-in for Cilium with Tailscale. Local code adds two CRDs, restarts Cilium, changes a host sysctl and disables UDP GSO in a proxy. | Select the networking and ingress requirements together. Test private access, Gateway discovery and large responses after a reboot. |
| Node Tailscale upgrades run through SSH over the daemon being upgraded. The updater uses a transient systemd service and rollback. | A replacement needs an independent recovery route and a fresh connection check. A successful install command alone is insufficient. |
| Bootstrap and identity read the cluster state. Local access scripts also retrieve a stored kubeconfig. | Decide how to issue fresh credentials when the stored certificate expires. Test Windows file permissions and failed refresh. |
| One operator token reaches five namespaces. Terraform owns application namespaces, Bitwarden references pass through nested positional patches and Helm shares ownership of Argo CD configuration with identity. | Put each object under one owner where possible. Separate network readers from identity readers. Render with real inputs replaced by test references. |
| Identity provisioning and even its destroy preflight depend on a working public login endpoint. The backup and restore programs total 2,126 lines and repeat archive, Kubernetes and SQLite code. | Separate infrastructure recovery from the service being recovered. Preserve the matching database and key, independent administrator access and explicit publication after recovery. |
| CI has separate change classification, deployment locking, lifecycle state, saved-plan checks and provider preflights. The lock covers Actions operations. Local restore and Argo CD sync are separate writers. | Define how maintenance excludes other writers. Verify retries after partial failures and prevent accidental recreation after teardown. |

## Application inventory

| Argo CD application | Behavior to account for |
| --- | --- |
| cloudnative-pg | Installs the operator and CRDs. No database cluster is declared in this repository. |
| public-ingress | One Gateway for three zones, wildcard and apex certificates, HTTP redirect and namespace opt-in. The shared issuer and certificate waves can make unrelated domains wait on one another. |
| external-dns | Proxied, upsert-only records for kurza.nl and dylannas.nl with a dedicated TXT owner. |
| external-dns-melanie | Separate Cloudflare credential, labels and TXT owner for melanievandegraaf.nl. Both local health scripts omit its direct rollout check. |
| pocket-id | SQLite on a 10 GiB Hetzner volume. The non-pruning claim still belongs to a Terraform-managed namespace. Bootstrap destruction also removes the matching Bitwarden key. |
| showcase-portfolio | A separate repository controls manifests under kubernetes. It currently uses Argo CD's default project. Confirm the external route and storage contract before changing ingress. |

The operations guide mentions Quad and test.kurza.nl. Neither has a corresponding application in the checked-in root. Do not infer a production requirement from those examples.

## Related open work

- [Isolated rebuild #49](https://github.com/KurzaCationer/infrastructure/issues/49) proposes kurza.click, independent state, credentials, DNS and tailnet identities, an empty-state installation and a destroy/reapply drill. The issue records Cloudflare activation as pending. Verify before any billable test.
- [SSH verification #47](https://github.com/KurzaCationer/infrastructure/issues/47) and [kubeconfig renewal #18](https://github.com/KurzaCationer/infrastructure/issues/18) cover private access and recovery.
- [Zone isolation #21](https://github.com/KurzaCationer/infrastructure/issues/21), [workload isolation #27](https://github.com/KurzaCationer/infrastructure/issues/27) and [Bitwarden access #25](https://github.com/KurzaCationer/infrastructure/issues/25) identify boundaries to test.
- [Scheduled backups #17](https://github.com/KurzaCationer/infrastructure/issues/17) and [credential rotation #22](https://github.com/KurzaCationer/infrastructure/issues/22) cover operations after installation.
- [Workflow privileges #26](https://github.com/KurzaCationer/infrastructure/issues/26) and [dependency updates #28](https://github.com/KurzaCationer/infrastructure/issues/28) cover the release process.

These issues inform the design. Their suggested implementations are still open decisions.
