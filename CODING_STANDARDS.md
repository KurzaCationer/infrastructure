# Coding Standards

Judgement-call review criteria for pull requests in this repository. Mechanical checks (formatting, linting, static types, workflow wiring, and manifest contracts) are enforced by automated tests and CI; reviews focus on the criteria below.

## Terraform Provider and Schema Migrations

- Verify live state compatibility before merging provider source changes, major version bumps, or resource schema migrations: confirm whether `terraform state replace-provider` or state imports are needed and verify against a read-only plan so production and rehearsal states migrate without unintended replacements.
- Document every required pre-merge or post-merge operator step (state migration commands, OIDC trust updates, or lockfile refreshes) in the PR body.

## Teardown Symmetry

- Every Argo CD `Application` omitting `resources-finalizer.argocd.argoproj.io` and every controller registering fail-closed admission webhooks must have matching ordered teardown in [cleanup_bootstrap.py](.github/scripts/cleanup_bootstrap.py) or `terraform/layers/02-bootstrap`.
- When introducing a CRD, finalizer, admission webhook, or cluster-scoped resource, verify the reverse destroy sequence handles both clean teardown and interrupted-destroy retries without deadlocking namespace termination.

## Secret Redaction

- Keep sensitive values—including multiline secrets such as `POCKET_OPERATOR_IP`, AWS SSM Parameter Store values, kubeconfigs, private keys, and API tokens—out of exception messages, stdout/stderr logs, Terraform plans, and PR or issue summaries.
- Redact secrets before interpolating command output or HTTP responses into error messages, and pass credentials via stdin or environment variables rather than CLI arguments.

## Domain Language

- Align user-facing documentation, comments, and new identifiers with the **Platform** domain vocabulary in [GLOSSARY.md](GLOSSARY.md).
- Respect the glossary's avoided terms: use **Infrastructure operator** rather than "Owner" for the operating role, and **Foundation** rather than "Bootstrap" or "base cluster" for durable account-level resources.
