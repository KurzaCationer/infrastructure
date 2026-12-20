# Isolate persistent foundation resources in a local-only layer

Durable, account-level AWS resources that must survive a **Full rebuild** live in `terraform/layers/00-foundation` with their own state key (`foundation/terraform.tfstate`), separate from `01-cluster`, `02-bootstrap`, and `03-identity`. It manages the backup bucket (`kurza-infrastructure-backups`) and its IAM policy, codifies the existing state bucket (`kurza-infrastructure-tf-state`) settings with `prevent_destroy = true`, and owns the IAM policies and reader identity used for AWS SSM Parameter Store. Only the **Infrastructure operator** runs `terraform apply` locally with admin credentials; `00-foundation` is excluded from `deploy.yml`, `destroy.yml`, and `disaster-recovery-reset.yml` (`dr_reset.py`).

## Considered Options

- **CI `workflow_dispatch` apply with elevated IAM permissions**: Rejected because granting the GitHub Actions OIDC role write access to IAM policies, bucket lifecycles, or `foundation/terraform.tfstate` creates a self-modification and lock-out risk with a wide blast radius.
- **Managing the GitHub OIDC role/`tf-state-access`, Tailscale, Cloudflare, and GitHub settings in `00-foundation`**: Rejected because the OIDC role and `tf-state-access` policy are required to reach Terraform's state backend (circular dependency), and managing Tailscale/Cloudflare account-level policy requires extra bootstrap API tokens while risking operator lock-out. Those stay in the manual [setup checklist](../setup.md).

## Consequences

- [validate.yml](../../.github/workflows/validate.yml) runs `Validate foundation` offline (`-backend=false`) as a 5th required branch-protection check alongside `cluster`, `bootstrap`, `identity`, and `manifests`.
- Initial adoption uses temporary `import` blocks that are removed once the live resources are in `foundation/terraform.tfstate`.
