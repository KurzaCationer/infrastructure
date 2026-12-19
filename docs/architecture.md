# Ownership and startup order

| Owner | Scope |
| --- | --- |
| Terraform cluster (`01-cluster`) | Hetzner server, network, firewall, Tailscale node and daemon upgrades, k3s with Flannel, standard Gateway API definitions and kube-hetzner add-ons |
| Terraform bootstrap (`02-bootstrap`) | Namespace labels, Bitwarden operator auth secrets, Pocket ID encryption/API keys, initial Argo CD bootstrap (with pre-delete cleanup Job) and the `argocd-apps` root Application |
| Argo CD | Self-managed Argo CD upgrades, Bitwarden SM operator, Tailscale operator (including Argo CD's ProxyGroup and private Ingress), Traefik, shared Gateway, issuers, certificates, DNS controllers, CloudNativePG, portfolio project, portfolio application and Pocket ID workload |
| Terraform identity (`03-identity`) | Pocket ID administrator group and OIDC client, client secret in Bitwarden and Kubernetes, and only the `oidc.config` key of `argocd-cm` |

The three Terraform roots retain their S3 keys under `cluster`, `bootstrap` and `identity`. Each root reads the earlier outputs it needs. Keep state history private. Local and CI access still depend on the cluster admin certificate in state.

## Networking choice

The pinned kube-hetzner 3.3.0 validation contract supports Flannel with Tailscale. Cilium requires an experimental opt-in and the earlier installation added host and proxy tuning. Flannel uses the [k3s network policy controller](https://docs.k3s.io/networking/networking-services#network-policy-controller). The presence of a controller alone does not isolate workloads.

Traefik preserves the external HTTPRoute contract. The module's built-in installer selects five Gateway definitions. [Traefik 3.7.20](https://github.com/traefik/traefik/blob/v3.7.20/pkg/provider/kubernetes/gateway/client.go) also watches TLSRoute and BackendTLSPolicy. The cluster installs all seven standard definitions before bootstrap starts Argo CD and installs Traefik. No second controller or forced restart is needed in the configuration.

Traefik uses a DaemonSet and ClusterIP service. Host ports 80 and 443 map to 8000 and 8443. The [Gateway listeners match the container entrypoints](https://doc.traefik.io/traefik/master/reference/routing-configuration/kubernetes/gateway-api/). Tailscale handles Argo CD's private Ingress independently. No public SSH or Kubernetes API rules are configured.

## GitOps inputs

Terraform installs Argo CD using the shared [argocd/values/argocd.yaml](../argocd/values/argocd.yaml) plus a bootstrap-only `extraObjects` pre-delete cleanup Job, then ignores `version` and `values` so Argo CD self-manages via GitOps afterward. The root Application is declared directly via the official `argocd-apps` chart and passes only five dynamic or tenant-specific values (`organizationId`, `publicIPv4`, `encryptionKeySecretId`, `apiKeySecretId`, and `argocdUrl`) into the chart in `argocd/root/`. Static configuration (hostnames, admin group, US Bitwarden endpoints, and Bitwarden secret UUIDs for Cloudflare and Tailscale) lives in Git under `argocd/`.

Bootstrap creates namespaces and `bitwarden-auth` secrets before Argo CD starts, and retains them during teardown until the Argo CD pre-delete Job deletes the root Application, Tailscale Ingress, and ProxyGroup in order. The `argocd`, `bitwarden-operator`, and `tailscale-operator` Applications intentionally omit Argo CD resource finalizers so those controllers remain available throughout cleanup. The Pocket ID workload waits for its Bitwarden mapping; its persistent claim has pruning and deletion disabled in Argo CD, though removing the namespace can still delete it.
