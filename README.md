# Infrastructure

One Hetzner CAX21 in Nuremberg runs k3s on Leap Micro. Terraform provisions the node, platform and identity. Argo CD reconciles workloads. Maintenance on the single node can interrupt all services.

**This is a fresh-install replacement.** The configuration intentionally shares production names, state keys and domains with the original installation. Complete [cutover](docs/operations.md#cutover) before publishing this tree to main. An existing Argo CD installation can follow changes even when Terraform is disabled.

| GitHub workflow | When to run it |
| --- | --- |
| [Validate](.github/workflows/validate.yml) | Every pull request or on demand. Runs without infrastructure credentials. |
| [Deploy](.github/workflows/deploy.yml) | Dispatch manually for first installation. Optionally build an ARM image. Subsequent infrastructure changes on main deploy while enabled. |
| [Pocket ID enrollment](.github/workflows/pocket-id-enrollment.yml) | Release a claimed installation, restrict access or pause deployments for maintenance. Backup and restore manage the pause automatically. |
| [Destroy](.github/workflows/destroy.yml) | Confirm data recovery or retirement, then tear down in reverse order. Leaves automatic deployment disabled. |

## Read next

- [Account setup](docs/setup.md) and [operating procedures](docs/operations.md)
- [Cluster and Argo CD access](docs/access.md) and [Pocket ID recovery](docs/pocket-id.md)
- [Architecture](docs/architecture.md), [credential handling](docs/security.md) and [local checks](docs/development.md)
- [Original repository review](docs/baseline.md)
