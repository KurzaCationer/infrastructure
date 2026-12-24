# Rules

- Use git for small non-implementation changes that don't need pull requests; use GitHub native stacked PRs (`gh stack`) for stacked implementation changes.
- Always commit with conventional commit syntax.

## Stack-Aware CI Gate Invariants

This repository uses `.github/workflows/_stack-ci-gate.yml` to skip redundant validation runs on mid-stack `gh stack` PRs while running full path-selected validation on bottom, top, and standalone PRs. Preserve these invariants when editing workflows:

1. **NEVER add `edited` or `labeled` to `.github/workflows/validate.yml` (`on.pull_request.types`).**
   - A skipped run triggered by a PR description edit or unrelated label on the same commit SHA overwrites a failed required status check with green. Keep `edited`/`labeled` isolated in `.github/workflows/stack-ci-retrigger.yml`.
2. **ALWAYS use fail-open expressions on gated jobs**:
   - Every gated job in `validate.yml` MUST check `needs.stack-gate.outputs.should-run != 'false'` (never `== 'true'`).
3. **ALWAYS keep `ci-required` (`CI Required`) and the 5 static validation job names in sync**:
   - Keep `Validate foundation`, `Validate cluster`, `Validate bootstrap`, `Validate identity`, and `manifests` static, and keep `ci-required.needs` aligned with `stack-gate`, `changes`, and all validation jobs.
   - Keep `if: ${{ always() && !cancelled() && !github.event.deleted }}` on `ci-required`.
4. **ALWAYS pin remote GitHub Actions to full 40-character commit SHAs** (`tests/test_workflows.py` enforces this across `.github/**/*.yml`).
5. **NEVER cancel post-merge runs on `main`**: keep `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`.
6. **NEVER add `actions/checkout` to `_stack-ci-gate.yml`**, and keep non-`gh-stack` PRs fail-safe (`should-run = 'true'`) and draft PRs treated the same as ready PRs.
7. **Keep `validate.yml` environment-free (no cloud credentials / `id-token`)**: `stack-gate` may only request `contents: read` and `pull-requests: read`.

## Using gh stack with the CI gate

Use `gh stack` for dependent PRs. The gate reads GitHub's native `pr.stack`
metadata. Chaining PR base branches alone does not establish stack membership.
By default, CI runs on the bottom and top PRs and skips middle PRs. Drafts
follow the same rule. Missing stack metadata or API errors leave CI enabled.

- Inspect the stack with `gh stack view --json`.
- Start with `gh stack init`, commit the first layer, then run `gh stack add`
  before committing each additional layer. Submit with `gh stack submit --auto`.
- After changing a lower layer, run `gh stack rebase --upstack` and resubmit.
  Avoid interactive `gh stack modify` in automation.
- After the bottom PR squash-merges, run `gh stack sync` so the remaining
  layers rebase and CI can run on the new bottom PR.
- To test a skipped middle PR, run `gh pr edit <number> --add-label run-ci`.
  Without the retrigger workflow and its token, also rerun the skipped CI
  workflow with `gh run rerun <run-id>`.
