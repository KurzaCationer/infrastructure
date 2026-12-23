# Skip k3s Secret encryption at rest

We leave k3s `--secrets-encryption` disabled on the single-node cluster. On a single node without an external KMS, the encryption key sits on the same host disk as the Kubernetes datastore while the same application and platform credentials already live in AWS SSM Parameter Store and Terraform S3 state, so enabling local encryption adds rebuild and rotation fragility without meaningfully reducing host-compromise risk.

## Considered Options

- **Local k3s `--secrets-encryption` with an on-node key**: Rejected because any host-root compromise that reads the datastore can also read the local encryption config, while key loss or rotation errors can break cluster recovery and migrations.
- **External AWS KMS provider**: Rejected for the same cost and operational-complexity reasons as a customer-managed KMS key in [ADR 0005](0005-use-aws-ssm-and-external-secrets.md).

## Consequences

- Security boundaries continue to rely on private node/API access over Tailscale, AWS SSM path-scoped IAM policies, Terraform state protection, and encrypted off-cluster **Shared sign-in** backups.
- Revisit this decision if the **Platform** expands to multi-node hosting or adds workloads with compliance requirements that mandate datastore encryption backed by an external KMS.
