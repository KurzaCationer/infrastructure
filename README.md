# Infrastructure

This repository runs a personal Kubernetes platform for the owner and trusted collaborators. One Hetzner server hosts k3s, shared sign-in through Pocket ID and applications deployed with Argo CD. Maintenance or node loss can interrupt all services.

> [!WARNING]
> **Before merging the rework into `main`**, review the [cutover procedure](docs/operations.md#cutover). The previous installation watches `main` independently of Terraform. Both versions use the same state keys, production domains and tailnet service. Publishing this tree can affect the old cluster before anyone runs Deploy.

## Start with the task

| I need to… | Read |
| --- | --- |
| Understand what the platform promises | [Goals and responsibilities](docs/platform.md) · [Glossary](GLOSSARY.md) |
| Find what owns a resource or triggers a change | [Architecture](docs/architecture.md) |
| Prepare accounts and install the platform | [Setup](docs/setup.md) · [First administrator](docs/pocket-id.md#administrator-enrollment) |
| Connect to the cluster or check its health | [Operator access](docs/access.md) |
| Maintain the installation or retire it | [Operations](docs/operations.md) · [Credentials](docs/security.md) |
| Back up or restore sign-in | [Pocket ID recovery](docs/pocket-id.md#recovery-and-upgrades) · [Matching encryption key](docs/pocket-id-encryption-key.md) |
| Test a change before publishing it | [Development and validation](docs/development.md) |

## What changes production

Use GitHub Actions for routine infrastructure changes. [Validate](.github/workflows/validate.yml) checks pull requests without infrastructure credentials. The first [Deploy](.github/workflows/deploy.yml) is manual. Once enabled, selected infrastructure changes on `main` trigger it automatically.

Argo CD independently follows `main` for platform configuration and the portfolio’s `deploy/production` branch for application releases. Pausing Deploy does not freeze GitOps.

[Pocket ID enrollment](.github/workflows/pocket-id-enrollment.yml) controls public sign-in access and maintenance pauses. [Destroy](.github/workflows/destroy.yml) can remove both the sign-in database and its encryption key. Verify [recovery material](docs/pocket-id.md#verify-recovery-before-maintenance) before teardown if any data must survive.
