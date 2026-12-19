# Ownership and startup order

| Owner | Scope |
| --- | --- |
| Terraform cluster | Hetzner server, network, firewall, Tailscale node, k3s with Flannel, standard Gateway API definitions and kube-hetzner add-ons |
| Terraform bootstrap | Namespace labels, Bitwarden authentication, identity keys, Traefik, Tailscale and Bitwarden operators, Argo CD and its root Application |
| Argo CD | The shared Gateway, issuers, certificates, DNS controllers, CloudNativePG, portfolio project, portfolio application and Pocket ID workload |
| Terraform identity | Pocket ID administrator group and OIDC client, client secret in Bitwarden and Kubernetes, and only the oidc.config key of argocd-cm |

The three Terraform roots retain their S3 keys under cluster, bootstrap and identity. Each root reads the earlier outputs it needs. Keep state history private. Local and CI access still depend on the cluster admin certificate in state.

## Networking choice

The pinned kube-hetzner 3.3.0 validation contract supports Flannel with Tailscale. Cilium requires an experimental opt-in and the earlier installation added host and proxy tuning. Flannel uses the [k3s network policy controller](https://docs.k3s.io/networking/networking-services#network-policy-controller). The presence of a controller alone does not isolate workloads.

Traefik preserves the external HTTPRoute contract. The module's built-in installer selects five Gateway definitions. [Traefik 3.7.20](https://github.com/traefik/traefik/blob/v3.7.20/pkg/provider/kubernetes/gateway/client.go) also watches TLSRoute and BackendTLSPolicy. The cluster installs all seven standard definitions before bootstrap installs the controller. No second controller or forced restart is needed in the configuration.

Traefik uses a DaemonSet and ClusterIP service. Host ports 80 and 443 map to 8000 and 8443. The [Gateway listeners match the container entrypoints](https://doc.traefik.io/traefik/master/reference/routing-configuration/kubernetes/gateway-api/). Tailscale handles Argo CD's private Ingress independently. No public SSH or Kubernetes API rules are configured.

## GitOps inputs

The root Application feeds named Helm values into the chart in argocd. Its six child Applications have explicit sources. The public ingress chart owns the three zones and two independent certificate issuers. Both DNS controllers use separate scoped credentials and upsert-only records. The external portfolio project allows only Deployment, Service and HTTPRoute in showcase-portfolio. CloudNativePG installs the operator without provisioning a database.

Bootstrap creates operator authentication before Argo CD starts. The Pocket ID workload waits for its Bitwarden mapping. Its persistent claim has pruning and deletion disabled in Argo CD. Removing the namespace can still delete it. During teardown Helm waits for private ingress cleanup while the Tailscale operator is available.
