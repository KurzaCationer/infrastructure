# Local Terraform

Run commands from the repository root. Requires Terraform **>= 1.16.6, < 2.0**,
AWS credentials for the state bucket and a tailnet connection.

Apply **cluster → bootstrap → identity**. Pocket ID must be ready before identity.

## Dependency updates

Once `renovate.json` is on `main`, enable GitHub Issues and grant the
[Renovate app](https://github.com/apps/renovate) access to this repository.
Check the Dependency Dashboard issue after the first scan. Look for Terraform
providers and modules, Helm charts in Terraform and Argo CD, GitHub Actions,
Pocket ID, kubectl, Cilium and the Terraform and Tailscale CLI versions.

Renovate opens updates on Mondays from midnight to 06:00 Amsterdam time.
It groups CloudNativePG and ExternalDNS chart patches for automatic rebase
merge after checks pass. Other version updates share a manual review PR.
Lock file maintenance can run separately. Renovate commits and PR titles use
`chore(deps):`. Preserve the title when squashing a manual PR.

When Renovate changes the kube-hetzner version, **Refresh Renovate Terraform
lock** runs `terraform init -backend=false -upgrade` in the cluster layer.
Review all provider changes in the resulting lock file commit. GitHub may ask
you to **Approve workflows to run** on that commit. Renovate ignores the
Actions bot as a contributor so it can still rebase the branch. To retry on
the open infrastructure dependencies PR, run the workflow manually on `main`.

Renovate tracks `tailscale_node_version` in `terraform/cluster/main.tf` separately
from the operator chart and CI client. The pin controls cloud-init and existing
nodes. A change to the pin, node ID or updater triggers the cluster apply to
check the installed binaries. Normal plans do not poll nodes for drift.
To repeat the check, plan with
`-replace='terraform_data.tailscale_version["control-plane:<key>"]'`
using the actual address from `terraform state list`.

The single control plane may briefly lose SSH and API connectivity on restart.
Keep Hetzner console access available. The systemd job restores the previous
binaries on local health failure. If SSH drops, verify `tailscale status` and
`tailscale version --daemon` on the node before retrying the apply. Check
`journalctl -u tailscaled` for daemon errors. Add rollout serialization before
expanding to multiple nodes because Terraform can update them concurrently.

PR checks validate affected Terraform layers and their dependents. They run
mocked Terraform tests for each selected layer and check the bootstrap
dependency graph when bootstrap is selected. The manifests check runs
workflow and backup tests. It uses the mocked `fresh_credentials` bootstrap
test to render the pinned Argo CD release, root Application and Tailscale
credentials with Terraform's actual values. It applies the root and child
Kustomize patches and renders the workload charts, including both DNS controllers.
To repeat it from the repository root with PyYAML, kubectl, Helm and Terraform,
run the following commands. Provider and chart downloads need network access.

```sh
terraform -chdir=terraform/bootstrap init -backend=false -input=false -lockfile=readonly
python3 .github/scripts/check_manifests.py
```

These checks use no cloud or cluster credentials and do not test cluster readiness.
Changes on `main` can trigger Terraform apply or Argo CD sync. Check cluster
compatibility before approving kubectl minor or major updates in the dashboard.

The main branch ruleset requires `Validate cluster`, `Validate bootstrap`,
`Validate identity` and `manifests` on an up-to-date branch. Keep these jobs
enabled for every pull request and update the ruleset if their names change.

Required checks report on every PR, skipping work for unaffected paths.
Argo CD, bootstrap charts, values, main configuration, outputs, the mock
credentials test and Renovate configuration trigger manifest rendering.
Layer tests alone never deploy. README files and the
separate hcloud-init build inputs do not trigger Terraform work.

## Reconciliation on main

A push that changes any layer or shared Terraform automation requests a full
deployment. Test-only changes, documentation and manifest-only checks stay
out of the deployment queue. An unavailable diff base requests all layers.
Manual **Terraform Apply** runs and successful default-branch initialization
also request all layers.

After acquiring the [shared lock](setup.md#deployment-queue), the workflow
pins the current tip of `main`, reads the live gate and validates all three
layers at that commit. It applies **cluster → bootstrap → identity** in order.
A failed validation or apply stops downstream work. The next eligible run
starts from cluster even if only identity changed, so it covers superseded
pushes and partially applied changes. The [saved-plan guard](operations.md#protected-terraform-resources)
applies to each layer. Identity still waits for Pocket ID enrollment.

For immediate recovery, fix the failure and dispatch **Terraform Apply** on
`main`. Retrying only failed jobs can reuse the previous run's validated commit.
Run the workflow tests offline with Python and PyYAML from the repository root.

```sh
python3 -m unittest discover -s .github/scripts
```

Keep the Terraform minimum version and this guide in sync when changing local
requirements. Review Packer and its hcloud plugin manually using the
[snapshot build guide](../terraform/cluster/hcloud-init/README.md). Their
versions are coupled to installer checks and the security bundle checksums.

## Inputs

Set `BW_ACCESS_TOKEN` and `BW_ORGANIZATION_ID` for Bitwarden.
For EU/self-hosted instances, also set `BW_API_URL` and `BW_IDENTITY_API_URL`.
The account needs read access to cluster credentials and read/write access to
the identity project.

### Cluster

Set:

- `TF_VAR_bitwarden_secret_ids`: the `BWS_SECRET_IDS` JSON from [setup](setup.md).
- `TF_VAR_tailscale_magicdns_domain`: the tailnet domain.
- `TF_VAR_tailscale_auth_key`: a fresh key for durable `tag:kurza-cluster` nodes.

Use only UUIDs in `BWS_SECRET_IDS`. Terraform checks the Hetzner token and
SSH key references. The deployment workflow checks `cf_waf_token` separately.
Keep credentials in environment variables. Terraform can print the entire
offending line of a local `.tfvars.json` file on validation failure.

Revoke the enrollment key after the run, including failures. Use a location in
`eu-central` and build a snapshot matching the server architecture before apply.
Changing architecture replaces the node.

### Bootstrap

Set:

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

Replace `LAYER` with `cluster`, `bootstrap` or `identity`:

```sh
terraform -chdir=terraform/LAYER init -reconfigure -backend-config="bucket=YOUR_BUCKET" -backend-config="region=YOUR_REGION"
terraform -chdir=terraform/LAYER plan -out=deployment.tfplan
terraform -chdir=terraform/LAYER apply deployment.tfplan
```

Commit provider lock files. Keep state, plans, credentials and local variable
files out of Git.

## Validation

Requires Terraform and network access for module and provider downloads.

Run from the repository root:

```sh
terraform fmt -check -recursive terraform
terraform -chdir=terraform/cluster init -backend=false
terraform -chdir=terraform/cluster validate
terraform -chdir=terraform/cluster test
terraform -chdir=terraform/bootstrap init -backend=false
terraform -chdir=terraform/bootstrap validate
terraform -chdir=terraform/bootstrap test
python3 terraform/bootstrap/tests/credentials_graph.py
terraform -chdir=terraform/identity init -backend=false
terraform -chdir=terraform/identity validate
terraform -chdir=terraform/identity test
```
