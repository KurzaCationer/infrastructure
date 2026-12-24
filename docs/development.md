# Validate a change

Run the single cross-platform local check entrypoint from the repository root (works on Linux and Windows PowerShell, running `unittest` plus `ruff`, `pyright`, `shellcheck`, and `actionlint` when installed):

```bash
python scripts/check.py
# Include Terraform fmt/init/validate/test and manifest rendering:
python scripts/check.py --terraform --manifests
```

For full parity with Linux CI (Bash, Python 3.12+, PyYAML, Terraform and Helm; Terraform supports 1.16.6 through 1.x — match the [CI pin](../.github/actions/terraform/action.yml) when reproducing a failure). No cloud credentials are needed. Image and chart checks download dependencies.

```bash
set -e
export PYTHONPATH=.github/scripts
python3 -m unittest discover -s tests
ruff check .github/scripts scripts tests
pyright
shellcheck images/build.sh terraform/layers/01-cluster/update-tailscale.sh terraform/layers/01-cluster/tests/update-tailscale.sh
actionlint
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

PowerShell users can run `python scripts/check.py` directly (it resolves PyYAML via `uv` automatically when absent from the active Python), or run the Python suite manually with `$env:PYTHONPATH = '.github/scripts'` followed by `python -m unittest discover -s tests`. Keep LF endings for the image bundle. When invoking `gh` from Windows PowerShell, pass markdown containing backticks via `--body-file` (PowerShell treats backticks as escape characters), and run multi-statement Python snippets from script files rather than multiline `python -c`.

The full [Validate](../.github/workflows/validate.yml) suite checks four Terraform roots and the manifests. The image check verifies the module’s bundle against an independent digest without running Packer. Passing checks do not prove live access, upgrades or [disaster recovery](platform.md#how-to-measure-recovery).

## Validation on a stacked PR (`gh stack`)

Each PR, including a draft, runs on open, reopen and head updates. A restack can update several PRs. A newer run cancels only the older run for that PR. Changing a title or marking a draft ready doesn't trigger another run directly in [Validate](../.github/workflows/validate.yml) (to prevent skipped runs on metadata edits from overwriting failing required checks).

The reusable [Stack CI Gate](../.github/workflows/_stack-ci-gate.yml) skips redundant validation on mid-stack `gh stack` PRs while running validation on the bottom PR (`position == 1`), top PR (`position == size`), and all standalone or non-`gh-stack` PRs (fail-safe). To force validation on a skipped mid-stack PR, add the `run-ci` label (re-triggered automatically when `STACK_CI_RERUN_TOKEN` is configured for [Stack CI Retrigger](../.github/workflows/stack-ci-retrigger.yml), or via **Re-run all jobs**).

On PRs that pass the stack gate, the [change selector](../.github/scripts/validation_changes.py) compares GitHub's test merge with its first parent, the PR's immediate base. For a documentation change stacked on a cluster change, the upper PR only runs the comparison. GitHub still reports all five static checks plus the `CI Required` summary check. Keep the conditions on individual jobs because [filtering out the entire workflow can leave required checks pending](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks#handling-skipped-but-required-checks).

| Change | Work selected |
| --- | --- |
| One Terraform layer | Its own checks. Bootstrap also renders both manifest profiles. |
| Image bundle | Cluster checks, including image verification and the upgrade simulation |
| Environment profiles | Cluster, bootstrap, identity and manifests |
| Argo CD | Manifests. Shared Argo CD values and the Pocket ID hostname also select bootstrap. |
| Scripts, workflows, `pyproject.toml`, `.github/actionlint.yaml` or tests | Python/shell/workflow lints and unit tests in `manifests`. Changes to rendering inputs also run Terraform and Helm. |
| Shared validation logic (`validate.yml`, `_stack-ci-gate.yml`, `validation_changes.py`), unknown paths or an uncertain comparison | Full suite |

Keep the selector and its tests up to date when adding cross-directory dependencies. Manual Validate runs and pushes to `main` run the full suite. Require only `CI Required` from GitHub Actions in the `main` ruleset.

### Using `gh stack`

Use `gh stack` for dependent PRs. The gate reads GitHub's native `pr.stack` metadata; chaining PR base branches alone does not establish stack membership. Drafts follow the same gate rule as ready PRs, and missing stack metadata or API errors leave CI enabled.

- Inspect the stack with `gh stack view --json`.
- Start with `gh stack init`, commit the first layer, then run `gh stack add` before committing each additional layer. Submit with `gh stack submit --auto`.
- After changing a lower layer, run `gh stack rebase --upstack` and resubmit. Avoid interactive `gh stack modify` in automation.
- After the bottom PR squash-merges, run `gh stack sync` so the remaining layers rebase and CI can run on the new bottom PR.
- To test a skipped middle PR, run `gh pr edit <number> --add-label run-ci`. Without the retrigger workflow and its token, also rerun the skipped CI workflow with `gh run rerun <run-id>`.

### Stack-aware CI gate invariants

Preserve these invariants when editing workflows (`tests/test_workflows.py` enforces them mechanically):

1. **Never add `edited` or `labeled` to `.github/workflows/validate.yml` (`on.pull_request.types`).** A skipped run triggered by a PR description edit or unrelated label on the same commit SHA overwrites a failed required status check with green. Keep `edited`/`labeled` isolated in [stack-ci-retrigger.yml](../.github/workflows/stack-ci-retrigger.yml).
2. **Always use fail-open expressions on gated jobs**: every gated job in `validate.yml` must check `needs.stack-gate.outputs.should-run != 'false'` (never `== 'true'`).
3. **Keep `ci-required` (`CI Required`) and the 5 static validation job names in sync**: keep `Validate foundation`, `Validate cluster`, `Validate bootstrap`, `Validate identity`, and `manifests` static, keep `ci-required.needs` aligned with `stack-gate`, `changes`, and all validation jobs, and keep `if: ${{ always() && !cancelled() && !github.event.deleted }}` on `ci-required`.
4. **Pin every remote GitHub Action to a full 40-character commit SHA** across `.github/**/*.yml`.
5. **Never cancel post-merge runs on `main`**: keep `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`.
6. **Never add `actions/checkout` to `_stack-ci-gate.yml`**, keep non-`gh-stack` PRs fail-safe (`should-run = 'true'`), and treat draft PRs the same as ready PRs.
7. **Keep `validate.yml` environment-free (no cloud credentials / `id-token`)**: `stack-gate` may only request `contents: read` and `pull-requests: read`.

## After a stack merge

Each eligible push to `main` gets its own [production deployment](../.github/workflows/deploy.yml). Check the deployment for each change, even when several PRs land together.

After a bottom PR squash-merges, run `gh stack sync` to rebase the remaining layers and trigger validation on the new bottom PR. GitHub automatically deletes merged head branches.

## Dependency updates

[Renovate](../renovate.json) schedules ordinary dependency updates for Mondays from 00:00 to 06:00 Amsterdam time. Existing branches can receive new versions and conflict fixes during the week. Vulnerability alerts are exempt from the weekly schedule.

For manually reviewed PRs, including version pins, Renovate rebases on conflicts. ExternalDNS chart patches stay current with `main` so they can merge automatically after checks pass.

If GitHub blocks a reviewed PR because it is behind `main`, wait for any active stack to finish merging. Then tick the PR's [rebase/retry checkbox](https://docs.renovatebot.com/updating-rebasing/#manual-rebasing) once. Save any manual edits first because Renovate regenerates the branch. Review the refreshed diff and wait for the required checks before merging.

Review coupled changes together.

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

Use private environment variables for the inputs below (no Bitwarden credentials are required; secrets are stored in AWS SSM Parameter Store). Keep plans, credentials and variable files out of Git and logs.

### Cluster

Set `TF_VAR_tailscale_magicdns_domain` and `TF_VAR_tailscale_auth_key` (with AWS credentials able to read `/kurza-infrastructure/provisioning/*`). Use a fresh key for a durable `tag:kurza-cluster` node. Revoke it after the run, including failures.

### Bootstrap

Set `TF_VAR_state_bucket`, `TF_VAR_aws_region`, `TF_VAR_tailscale_magicdns_domain`, `TF_VAR_eso_aws_access_key_id`, `TF_VAR_eso_aws_secret_access_key` and `TF_VAR_eso_aws_credentials_revision`. Supply the ephemeral credentials at plan and apply, including destroy. Cluster state must be readable.

### Identity

Set `TF_VAR_state_bucket` and `TF_VAR_aws_region`. Both earlier states, the cluster API and Pocket ID must be reachable for normal reconciliation.

### Review a private plan

```bash
terraform -chdir="$dir" plan -out=deployment.tfplan
terraform -chdir="$dir" show deployment.tfplan
```

Stop on unexpected replacements or missing state. For an approved repair, apply only the reviewed file with `terraform -chdir="$dir" apply deployment.tfplan`. Remove the private plan afterwards. Verify service health before resuming.
