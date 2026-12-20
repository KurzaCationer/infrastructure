# Let Argo CD manage its own upgrades

Terraform installs Argo CD and its root Application, then Argo CD reconciles its own chart alongside the other controllers. This keeps routine controller upgrades in GitOps and gives Terraform a way to start a cluster from scratch.

## Consequences

Terraform [ignores changes to the Argo CD chart version and values](../../terraform/layers/02-bootstrap/main.tf) after installation. Ordered teardown cleanup of the root `Application` and Tailscale ingress resources therefore runs in an explicit [pre-destroy script](../../.github/scripts/cleanup_bootstrap.py) rather than a Helm pre-delete hook inside those ignored values, so cleanup logic stays current on existing installations.
