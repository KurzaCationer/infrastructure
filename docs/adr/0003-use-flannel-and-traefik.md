# Use Flannel and Traefik with Tailscale

The previous Cilium configuration required an experimental Tailscale option, host and proxy tuning, and a controller restart during provisioning. We chose Flannel for pod networking and Traefik for ingress to simplify private cluster access while keeping the Gateway API routes that application maintainers already use.

## Consequences

The [cluster](../../terraform/layers/01-cluster/main.tf) installs the Gateway API definitions and enables network policy support. [Traefik](../../argocd/root/templates/traefik.yaml) handles public ingress. Application traffic still requires explicit policies to isolate it from shared services.
