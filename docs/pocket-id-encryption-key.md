# Preserve the Pocket ID encryption key

A database and its encryption key must travel together. The key lives in AWS SSM Parameter Store (`/kurza-infrastructure/identity/pocket-id-encryption-key`), bootstrap state and the [encrypted backup](pocket-id.md#recovery-and-upgrades). The provisioning API key and Argo CD client secret serve different purposes.

## Recovery

If the SSM parameter survives but its resource is missing from state, confirm the parameter matches the database. [Pause changes](operations.md#pause-and-resume) where available and initialize the [bootstrap backend and inputs](development.md#bootstrap). Import by parameter name in a private terminal.

```sh
terraform -chdir=terraform/layers/02-bootstrap import aws_ssm_parameter.pocket_id_encryption /kurza-infrastructure/identity/pocket-id-encryption-key
```

Review a private plan before applying anything. Stop if it would replace the key. If the parameter is gone, preserve the volume and recover using the matching archive. Generating a new value cannot recover existing data.

## Retirement

Bootstrap teardown removes the SSM parameters and the Pocket ID namespace. Deleting the namespace can delete the claim and underlying disk even with Argo CD pruning disabled. [Verify the backup](pocket-id.md#verify-recovery-before-maintenance) first unless the data is intentionally being retired.
