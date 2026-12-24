# Platform goals and responsibilities

This personal Kubernetes platform hosts applications for the owner and trusted collaborators. Running real services also gives the owner hands-on experience with Kubernetes. A [single node](adr/0001-run-kubernetes-on-one-node.md) keeps costs and maintenance low. If it fails, every service can go offline.

## Who is responsible

The owner chooses [trusted application repositories](architecture.md#trusted-application-repositories) and maintainers before enabling automatic deployment. The permission limits help contain mistakes in a release.

| [Role](../GLOSSARY.md) | Responsibilities |
| --- | --- |
| Infrastructure operator | Approve applications and domains. Run shared services, invite users, grant application access and recover services and data. |
| Application maintainer | Publish releases from the approved repository and assign roles within the application. No cluster administration is required. |

**Approving a DNS account lets an application request routes for [every domain in that account](architecture.md#public-traffic).** Review that scope whenever an application or domain is added.

Pocket ID provides shared sign-in for applications that opt in. Accounts are invitation-only by policy, declaratively enforced via `ALLOW_USER_SIGNUPS=disabled` in the [Pocket ID chart](../argocd/charts/pocket-id/templates/deployment.yaml). Each application needs a separate access grant.

## What must survive project loss

If the Hetzner project disappears, the operator must be able to rebuild services and restore their data without relying on a working Pocket ID installation.

| Goal | Current gap |
| --- | --- |
| Lose at most 24 hours of account changes | [Nightly backups](../.github/workflows/backup-pocket-id.yml) encrypt `/app/data` to the offline `age` public key after SQLite and state checks and upload to a separate versioned S3 bucket. A [freshness check](../.github/workflows/check-pocket-id-backup.yml) alerts if the newest archive exceeds 26 hours. Keep running a manual offline decryption check before planned maintenance. |
| Recover hosted application data | The tools cover Pocket ID today. Add storage and recovery support when an application needs it. |
| Recover without the old cluster | The [guarded state reset](../.github/workflows/disaster-recovery-reset.yml) and [sudden project loss runbook](operations.md#sudden-project-loss-full-rebuild) implement the **Full rebuild** path (archiving state, checking live API refusal and reconciling `02-bootstrap`/`03-identity` on restore). The first live sudden-loss **Recovery rehearsal** passed in `nbg1` (`20261223T215506Z-f0f7ec`; see [issue #49](https://github.com/KurzaCationer/infrastructure/issues/49)). |

## How to measure recovery

Rehearsals are optional. Start risky experiments and recovery rehearsals manually in a temporary, isolated installation while production continues serving users. Defer a live test if credentials cannot be isolated. Use the [Recovery test workflow](../.github/workflows/recovery-test.yml) and [rehearsal runbook](operations.md#recovery-rehearsal-sudden-loss).

**Test sudden loss first.** Preserve the test installation’s external accounts and state. Measure elapsed time from discovery until users can sign in and the restored applications serve their data. Use that result to set a recovery time target. A clean rebuild is a separate manual test.

- **RTO target**: **1 hour** (covers automated rebuild, restore, verification, operator browser checks, and operational margin).
- **Latest sudden-loss Recovery rehearsal** (`20261223T215506Z-f0f7ec`, `f618a99`, location `nbg1`, [issue #49](https://github.com/KurzaCationer/infrastructure/issues/49)):
  - Uninterrupted automated recovery phases sum: **`18m 47s`** (`reset_dead_cluster` `1m 0s` + `recovery_deploy` `11m 25s` + `restore_data` `3m 1s` + `enroll-release` `1m 33s` + `post_recovery_verify_and_backup` `1m 48s`).
  - First-run wall-clock `T0`→`T1`: `1h 11m 48s` (`32m 26s` non-prompt time, `39m 22s` operator wait, including mid-run debugging pauses).
