# Validate a change

Run from the repository root with a clean Linux checkout, Bash, Python 3.12+, PyYAML, Terraform and Helm. Terraform supports 1.16.6 through 1.x. Match the [CI pin](../.github/actions/terraform/action.yml) when reproducing a failure. No cloud credentials are needed. Image and chart checks download dependencies.

```bash
set -e
export PYTHONPATH=.github/scripts
python3 -m unittest discover -s tests
terraform fmt -check -recursive terraform
for layer in terraform/layers/*; do
  terraform -chdir="$layer" init -backend=false -input=false -lockfile=readonly
  terraform -chdir="$layer" validate
  terraform -chdir="$layer" test
done
bash images/build.sh verify
bash terraform/layers/01-cluster/tests/update-tailscale.sh
python3 tests/check_manifests.py
```

PowerShell users can run the Python suite with `$env:PYTHONPATH = '.github/scripts'` followed by `python -m unittest discover -s tests`. Keep LF endings for the image bundle.

[Validate](../.github/workflows/validate.yml) checks three Terraform roots and the manifests. The image check verifies the module’s bundle against an independent digest without running Packer. Passing checks do not prove live access, upgrades or [disaster recovery](platform.md#how-to-measure-recovery).

## Dependency updates

[Renovate](../renovate.json) runs on Mondays and can merge ExternalDNS chart patches automatically. Review coupled changes together.

- kube-hetzner, its Packer bundle and the [pinned digest](../images/build.sh)
- Traefik and Gateway API, Pocket ID and its Terraform provider
- Tailscale on the node, runner and operator, including the [restart probe](access.md#rebuild-verification)

For provider changes, run `terraform init -backend=false -upgrade` and `terraform providers lock -platform=linux_amd64 -platform=windows_amd64` in the affected root. Review and commit the lock file.

## Local Terraform

Use Actions for routine changes. Local writes bypass the workflow lock and saved-plan checks. For exceptional maintenance, [pause deployments](operations.md#pause-and-resume) and coordinate GitOps first. Never use a local apply to bootstrap public enrollment.

### Commands

Set `TF_STATE_BUCKET` and `AWS_REGION`. Authenticate to AWS. In Bash, select one root and initialize its backend. Run this for bootstrap and identity separately before offline backup verification.

```bash
layer=02-bootstrap  # 01-cluster, 02-bootstrap or 03-identity
dir="terraform/layers/$layer"
terraform -chdir="$dir" init -reconfigure -lockfile=readonly \
  -backend-config="bucket=$TF_STATE_BUCKET" -backend-config="region=$AWS_REGION"
```

For planning or import, also set `BW_ACCESS_TOKEN` and `BW_ORGANIZATION_ID`. Use private environment variables for the inputs below. Keep plans, credentials and variable files out of Git and logs.

### Cluster

Set `TF_VAR_bitwarden_secret_ids` to the [setup JSON](setup.md), `TF_VAR_tailscale_magicdns_domain` and `TF_VAR_tailscale_auth_key`. Use a fresh key for a durable `tag:kurza-cluster` node. Revoke it after the run, including failures.

### Bootstrap

Set `TF_VAR_state_bucket`, `TF_VAR_aws_region`, `TF_VAR_tailscale_magicdns_domain`, `TF_VAR_bitwarden_organization_id`, `TF_VAR_bitwarden_identity_project_id`, `TF_VAR_bitwarden_operator_access_token` and its `TF_VAR_bitwarden_operator_access_token_revision`. Supply the ephemeral token at plan and apply, including destroy. Cluster state must be readable.

### Identity

Set `TF_VAR_state_bucket` and `TF_VAR_aws_region`. Both earlier states, the cluster API and Pocket ID must be reachable for normal reconciliation.

### Review a private plan

```bash
terraform -chdir="$dir" plan -out=deployment.tfplan
terraform -chdir="$dir" show deployment.tfplan
```

Stop on unexpected replacements or missing state. For an approved repair, apply only the reviewed file with `terraform -chdir="$dir" apply deployment.tfplan`. Remove the private plan afterwards. Verify service health before resuming.
