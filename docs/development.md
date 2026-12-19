# Local development

Use Terraform 1.16.6 or later in the 1.x series, Python 3.12+, PyYAML, Bash, kubectl and Helm. Run from the repository root. Pull requests run all four required checks without cloud credentials. The image and chart checks download public dependencies.

```bash
export PYTHONPATH=.github/scripts
python3 -m unittest discover -s tests
terraform fmt -check -recursive terraform
for layer in cluster bootstrap identity; do
  terraform -chdir=terraform/$layer init -backend=false -input=false -lockfile=readonly
  terraform -chdir=terraform/$layer validate
  terraform -chdir=terraform/$layer test
done
for module in terraform/modules/*; do
  terraform -chdir="$module" init -backend=false -input=false
  terraform -chdir="$module" validate
  terraform -chdir="$module" test
done
bash images/build.sh verify
bash terraform/modules/tailscale-node-upgrade/tests/update-tailscale.sh
python3 tests/check_manifests.py
```

On PowerShell use `$env:PYTHONPATH = '.github/scripts'` and replace python3 with your Python executable. Use a Linux checkout with LF line endings for the image bundle. The verification command checks the module's manifest against the independent digest in images/build.sh before checking its files. The check never runs Packer.

## Dependency updates

Renovate runs on Mondays. Review module updates with their Packer bundle and verify the checksum change against the reviewed release. Check Traefik with Gateway API, Pocket ID with its provider, and all three Tailscale pins. Review kubectl compatibility before changing cleanup images. Patches to ExternalDNS and CloudNativePG retain their automatic merge rule.

Commit the three provider lock files. When a provider or module changes, run `terraform init -backend=false -upgrade` in the affected root and review the diff. Use `terraform providers lock -platform=linux_amd64 -platform=windows_amd64` for both CI and Windows. There is no separate Actions job writing commits into Renovate branches.

The Tailscale updater verifies release hashes, runs under systemd during a daemon restart and checks a new SSH session. Keep console access ready. Test ARM boot, private connectivity and login after changes. Validate backups before updating stateful components.

## Inputs

Set `BW_ACCESS_TOKEN` and `BW_ORGANIZATION_ID` for Bitwarden.
For EU/self-hosted instances, also set `BW_API_URL` and `BW_IDENTITY_API_URL`.
The account needs read access to cluster credentials and read/write access to
the identity project.

### Cluster

Set these environment variables.

- `TF_VAR_bitwarden_secret_ids`: the `BWS_SECRET_IDS` JSON from [setup](setup.md).
- `TF_VAR_tailscale_magicdns_domain`: the tailnet domain.
- `TF_VAR_tailscale_auth_key`: a fresh key for durable `tag:kurza-cluster` nodes.

Use only UUIDs in `BWS_SECRET_IDS`. Terraform checks the Hetzner token and
SSH key references. Actions validates the Hetzner and WAF references before Bitwarden lookup. Terraform validates provider references.
Keep credentials in environment variables. Terraform can print the entire
offending line of a local `.tfvars.json` file on validation failure.

Revoke the enrollment key after the run, including failures. Use a location in
`eu-central` and build a snapshot matching the server architecture before apply.
Changing architecture replaces the node.

### Bootstrap

Set these environment variables.

- `TF_VAR_state_bucket` and `TF_VAR_aws_region`.
- `TF_VAR_tailscale_magicdns_domain`.
- `TF_VAR_bitwarden_organization_id`.
- `TF_VAR_tailscale_operator_secret_ids`: the `BWS_OPERATOR_SECRET_IDS` JSON.
- `TF_VAR_bitwarden_identity_project_id`.
- `TF_VAR_bitwarden_operator_access_token`.
- `TF_VAR_bitwarden_operator_access_token_revision`: increment on token rotation.

For EU/self-hosted Bitwarden, also set `TF_VAR_bitwarden_api_url` and
`TF_VAR_bitwarden_identity_url`.

Keep the operator token available during both plan and apply, including destroy.
AWS credentials must also read cluster state.

### Identity

Set `TF_VAR_state_bucket` and `TF_VAR_aws_region`.
AWS credentials must read both cluster and bootstrap state.

## Commands

Local changes bypass the Actions lock and saved-plan guard. Use the [maintenance pause](operations.md#pause-and-resume) and review any planned replacement before proceeding. Use Deploy for initial provisioning so that the enrollment restriction is applied before Argo CD starts.

Replace `LAYER` with `cluster`, `bootstrap` or `identity`:

```sh
terraform -chdir=terraform/LAYER init -reconfigure -backend-config="bucket=YOUR_BUCKET" -backend-config="region=YOUR_REGION"
terraform -chdir=terraform/LAYER plan -out=deployment.tfplan
terraform -chdir=terraform/LAYER apply deployment.tfplan
```

Commit provider lock files. Keep state, plans, credentials and local variable
files out of Git.
