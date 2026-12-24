# Repository Guide

## Workflow
- Commit with conventional commit syntax.
- Use GitHub native stacked PRs (`gh stack`) for dependent changes and direct git for small non-implementation edits.

## Context Pointers
- **Task-to-doc map**: read `README.md` to locate architecture, setup, access, and recovery docs.
- **Domain language**: align user-facing docs and new identifiers with `GLOSSARY.md`.
- **Validation, `gh stack`, and CI-gate invariants**: read `docs/development.md` before running checks, stacking PRs, or editing `.github/workflows/` (`tests/test_workflows.py` enforces workflow invariants).
- **Review standards**: read `CODING_STANDARDS.md` for judgement-call criteria covering migrations, teardown symmetry, secret redaction, and terminology.
- **Operations and rehearsals**: read `docs/operations.md` for pause/resume, destroy, full rebuild, and recovery rehearsal runbooks.
- **Environment isolation**: read `environments/*.json` (`production.json`, `recovery-test.json`) for per-environment accounts, domains, buckets, SSM prefixes, and Tailscale tags.
