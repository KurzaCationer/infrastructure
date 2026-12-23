# Architecture

The platform runs on one schedulable k3s control plane with no workers. The [defaults](../terraform/layers/01-cluster/variables.tf) select a Hetzner CAX21 in Nuremberg. [Leap Micro, Flannel and Tailscale](../terraform/layers/01-cluster/main.tf) run on that node. See [why one node](adr/0001-run-kubernetes-on-one-node.md) and [what the platform must recover](platform.md).

## What applies a change

```mermaid
flowchart TD
    Git["Infrastructure repository · main"] -->|selected paths| Deploy["Deploy"]
    Deploy --> Cluster["01-cluster"]
    Cluster --> Gate["Pocket ID access check"]
    Gate --> Bootstrap["02-bootstrap"]
    Bootstrap -->|installs| Argo["Argo CD and root Application"]
    Git -->|argocd/root and values| Argo
    Portfolio["Portfolio · deploy/production"] -->|kubernetes directory| Argo
    Argo --> Controllers["Controllers, ingress and hosted apps"]
    Argo --> Pocket["Pocket ID"]
    Pocket -->|healthy and approved| Identity["03-identity via Actions"]
    Identity -->|SSO configuration| Argo
```

[Deploy](../.github/workflows/deploy.yml) runs Terraform for the cluster, bootstrap and identity layers. A push to `main` that changes only the [local foundation](adr/0004-isolate-persistent-foundation-layer.md), tests, or scripts used solely for backup checks, teardown, recovery reset or PR validation skips automatic deployment. A push that also changes a deployment input still queues a deployment under the shared production lock.

Argo CD watches application sources independently. The final arrow describes sign-in configuration. Argo CD can start and accept local administrator access before SSO is ready.

| Change | Owner and effect |
| --- | --- |
| Server, k3s, firewall, node Tailscale or Gateway API definitions | [Cluster](../terraform/layers/01-cluster/main.tf) provisions the node. [Daemon updates](../terraform/layers/01-cluster/tailscale.tf) check a new SSH session. OS and Kubernetes upgrades are manual. |
| Namespaces, access labels and generated Pocket ID credentials | [Bootstrap](../terraform/layers/02-bootstrap/credentials.tf) creates the prerequisites, writes `external-secrets/aws-ssm-auth`, and manages Pocket ID SSM parameters. |
| First Argo CD installation and root Application | [Bootstrap](../terraform/layers/02-bootstrap/main.tf) installs two Helm releases. The root points to `argocd/root` on `main` with pruning and self-healing enabled. |
| Controller upgrades, ingress, DNS and application manifests | [Argo CD](../argocd/root/templates/) reconciles child Applications, including [its own upgrades](adr/0002-let-argo-cd-manage-its-own-upgrades.md). |
| Argo CD login through Pocket ID | [Identity](../terraform/layers/03-identity/argocd.tf) creates the admin group and OIDC client, writes the client secret to SSM and Kubernetes, and owns only `oidc.config` in `argocd-cm`. Membership remains manual. |

A successful first Deploy can enable future deployments while Pocket ID is restricted. [Enrollment](../.github/workflows/pocket-id-enrollment.yml) verifies the selected volume claim and releases access before provisioning SSO. A failed identity apply can therefore leave sign-in publicly reachable. Check the actual restriction before retrying.

## What moved from the previous installation

The [previous bootstrap](https://github.com/KurzaCationer/infrastructure/blob/c8a281d98b1deb2172f6794be3fb53ad707e4ab3/terraform/bootstrap/main.tf) managed the Bitwarden and Tailscale operators and Argo CD upgrades in Terraform. The rework moves routine controller upgrades to Argo CD. The old root watched `argocd` as a Kustomize source. The new root renders a Helm chart at `argocd/root`. Both watch `main`.

Bootstrap supplies four root values — the public IPv4 address, two Pocket ID SSM parameter names and Argo CD URL. [Shared Argo CD values](../argocd/values/argocd.yaml), [DNS references](../argocd/charts/public-ingress/values.yaml) and [Tailscale references](../argocd/charts/tailscale-operator/values.yaml) live in Git. A new state bucket alone cannot isolate a test installation.

**Teardown cleanup runs outside Helm.** Terraform ignores Argo CD chart version and values after installation. Ordered deletion of the root `Application`, Tailscale `Ingress` and `ProxyGroup` therefore runs in [cleanup_bootstrap.py](../.github/scripts/cleanup_bootstrap.py) before bootstrap is destroyed, instead of via a Helm pre-delete hook.

CloudNativePG is intentionally omitted until the first hosted application needs a managed database cluster.

## Public traffic

Cloudflare proxies web requests to the node. The [firewall](../terraform/layers/01-cluster/cloudflare.tf) limits public web traffic to the configured proxy ranges. [Traefik](../argocd/values/traefik.yaml) maps host ports 80 and 443 to 8000 and 8443. The [Gateway](../argocd/charts/public-ingress/templates/gateway.yaml) has one HTTP redirect listener and six HTTPS listeners, one apex and one wildcard per zone. The [networking decision](adr/0003-use-flannel-and-traefik.md) explains the change from Cilium.

| DNS account | Domains | Approved application namespace | DNS record owner |
| --- | --- | --- | --- |
| [external-dns](../argocd/values/external-dns.yaml) | `kurza.nl`, `dylannas.nl` | `pocket-id`, `declarative-machine-config` | `kurza-infrastructure` |
| [external-dns-melanie](../argocd/values/external-dns-melanie.yaml) | `melanievandegraaf.nl` | `showcase-portfolio` | `tenchi-infrastructure` |

Two labels serve different purposes. A namespace’s `public-ingress` label lets its routes attach to matching listeners across the account. The route’s `public-dns` label selects the DNS controller. Each account has its own token and [issuer](../argocd/charts/public-ingress/templates/issuers.yaml). Both share the same Gateway and node. Check both accounts after changes.

## Trusted application repositories

The owner approves maintainers and deployment repositories before Argo CD follows them. The [portfolio](../argocd/root/templates/showcase-portfolio.yaml) tracks a moving branch. Its maintainer can release directly by updating `kubernetes` on `deploy/production`.

The previous deployment used Argo CD’s default project. The [showcase project](../argocd/root/templates/showcase-project.yaml) now permits only that repository, the `showcase-portfolio` namespace, and Deployment, Service and HTTPRoute resources. The operator owns the namespace and its [ingress label](../terraform/layers/02-bootstrap/locals.tf).

These limits reduce the impact of a mistaken release. Operator-owned [network policies](../argocd/charts/network-policies/templates/) isolate `showcase-portfolio` (ingress from `traefik` only; egress limited to DNS and public TCP 80/443 outside private, tailnet and link-local ranges), restrict `pocket-id` ingress to `traefik`, and restrict `argocd-server` ingress to `tailscale` and intra-namespace Argo CD pods (with the chart's allow-all `argocd-server` policy disabled in [argocd.yaml](../argocd/values/argocd.yaml)). Live enforcement verification remains [open work](https://github.com/KurzaCationer/infrastructure/issues/27).

## Private administration

The runner and the node join the tailnet under separate identities. SSH and Kubernetes API access use Tailscale. The [private Argo CD Ingress](../argocd/charts/tailscale-operator/templates/argocd-ingress.yaml) uses its own ProxyGroup. Tailscale terminates HTTPS and forwards HTTP to `argocd-server`. Funnel is disabled.

Keep [independent operator access](access.md) for recovery. A local Argo CD administrator can bypass a sign-in outage while Argo CD remains reachable. That account cannot recover a missing cluster.

## When the cluster disappears

All three rebuildable Terraform roots keep their former S3 keys. Bootstrap reads cluster state. Identity reads both earlier states. Persistent account-level AWS resources (backup bucket, state bucket settings, and SSM IAM resources) live in a separate [foundation layer](../terraform/layers/00-foundation/versions.tf) (`foundation/terraform.tfstate`) applied only locally by the **Infrastructure operator**; see [ADR 0004](adr/0004-isolate-persistent-foundation-layer.md).

| S3 object | Why it matters |
| --- | --- |
| `foundation/terraform.tfstate` | Tracks persistent **Foundation** resources (`kurza-infrastructure-backups`, state bucket settings, SSM IAM). Never touched by `deploy.yml`, `destroy.yml`, or `dr_reset.py`. |
| `cluster/terraform.tfstate` | Includes the old server and admin kubeconfig. Downloading it again cannot renew a certificate or recreate the server. |
| `bootstrap/terraform.tfstate` | Includes generated keys and references. Protect it alongside the matching Pocket ID backup. |
| `identity/terraform.tfstate` | Tracks the group, client and secrets. Resource names alone cannot prove they match a restored database. |
| `cluster/deployment-status` | The rework replaces the old `HCLOUD_INITIALIZED` variable with this [deployment marker](../.github/scripts/lifecycle.py). Argo CD does not consult it. |

**Project loss is different from planned teardown.** [Deploy](../.github/scripts/terraform_apply.py) blocks unexpected recreation of protected resources. [Destroy](../.github/workflows/destroy.yml) refreshes populated layers using the Kubernetes and Pocket ID APIs. Both APIs may be gone while all four S3 objects survive. Preserve state history, external credentials and backups. Use the guarded [disaster-recovery state reset](../.github/workflows/disaster-recovery-reset.yml) workflow to verify the old API is unreachable, archive all surviving state objects under `archive/<utc>/`, write empty Terraform v4 states and reset the deployment marker to `disabled` before a manual **Full rebuild**. Surviving external side effects (orphan SSM generated parameters under `/kurza-infrastructure/identity/`, stale Tailscale devices/services, Cloudflare DNS/WAF state and Hetzner capacity) still require manual inspection using the workflow summary checklist and the [sudden project loss runbook](operations.md#sudden-project-loss-full-rebuild).
