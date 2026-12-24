"""Check the workflow wiring that unit tests of the individual scripts cannot see."""
import re
import unittest
from pathlib import Path

import yaml

import environment_profile

GITHUB = Path(__file__).resolve().parents[1] / ".github"


def workflow(name):
    return yaml.load((GITHUB / "workflows" / f"{name}.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class WorkflowTests(unittest.TestCase):
    def test_mutations_queue_and_backups_run_on_schedule(self):
        for name in ("deploy", "destroy", "pocket-id-enrollment", "backup-pocket-id", "disaster-recovery-reset"):
            data = workflow(name)
            self.assertIn("terraform-deploy", data["concurrency"]["group"])
            self.assertEqual(data["concurrency"]["queue"], "max")
            self.assertIn("workflow_dispatch", data["on"])
            if name not in ("deploy", "backup-pocket-id"):
                self.assertEqual(list(data["on"]), ["workflow_dispatch"])
        self.assertIn("schedule", workflow("backup-pocket-id")["on"])
        check_backup = workflow("check-pocket-id-backup")
        self.assertIn("schedule", check_backup["on"])
        self.assertEqual(check_backup["jobs"]["check"]["environment"], "production")

    def test_validate_accepts_stacked_prs_on_all_bases_without_cloud_identity(self):
        validate = workflow("validate")
        self.assertEqual(validate["permissions"], {"contents": "read"})
        for name, job in validate["jobs"].items():
            self.assertNotIn("environment", job)
            if name == "stack-gate":
                self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "read"})
                self.assertEqual(job["uses"], "./.github/workflows/_stack-ci-gate.yml")
                self.assertEqual(job["if"], "${{ !github.event.deleted }}")
            else:
                self.assertNotIn("permissions", job)
        self.assertEqual(set(validate["on"]), {"pull_request", "push", "workflow_dispatch"})
        self.assertEqual(validate["on"]["push"]["branches"], ["main"])
        self.assertEqual(validate["on"]["pull_request"], {
            "types": ["opened", "reopened", "synchronize"],
        })
        self.assertIn("github.ref || github.run_id", validate["concurrency"]["group"])
        self.assertEqual(validate["concurrency"]["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")

    def test_validate_preserves_each_required_check_and_defaults_to_full_coverage(self):
        jobs = workflow("validate")["jobs"]
        changes = jobs["changes"]
        self.assertEqual(changes["needs"], "stack-gate")
        self.assertEqual(
            changes["if"],
            "${{ !cancelled() && github.event_name == 'pull_request' && needs.stack-gate.outputs.should-run != 'false' }}",
        )
        self.assertEqual(changes["steps"][0]["with"]["fetch-depth"], "2")
        for key in ("foundation", "cluster", "bootstrap", "identity", "manifests", "render"):
            self.assertEqual(changes["outputs"][key], "${{ steps.select.outputs." + key + " }}")
            if key == "render":
                continue
            job = jobs[key]
            self.assertEqual(job.get("name", key), "manifests" if key == "manifests" else f"Validate {key}")
            self.assertEqual(job["needs"], ["stack-gate", "changes"])
            self.assertEqual(
                job["if"],
                "${{ !cancelled() && !github.event.deleted && needs.stack-gate.outputs.should-run != 'false' "
                "&& needs.changes.outputs." + key + " != 'false' }}",
            )
        for index, name in enumerate(("foundation", "cluster", "bootstrap", "identity")):
            self.assertEqual(jobs[name]["env"]["LAYER"], f"{index:02d}-{name}")
            self.assertEqual(jobs[name]["steps"], jobs["foundation"]["steps"])
        steps = jobs["manifests"]["steps"]
        unittest_idx = next(i for i, step in enumerate(steps) if "unittest discover" in step.get("run", ""))
        for step in steps[: unittest_idx + 1]:
            self.assertNotIn("if", step)
        manifest_commands = "\n".join(step.get("run", "") for step in steps[: unittest_idx + 1])
        manifest_uses = [step.get("uses", "") for step in steps[: unittest_idx + 1]]
        self.assertIn("ruff check", manifest_commands)
        self.assertIn("pyright", manifest_commands)
        self.assertIn("shellcheck", manifest_commands)
        self.assertTrue(any(u.startswith("astral-sh/setup-uv@") for u in manifest_uses))
        self.assertTrue(any(u.startswith("raven-actions/actionlint@") for u in manifest_uses))
        self.assertTrue(steps[unittest_idx + 1:])
        for step in steps[unittest_idx + 1:]:
            self.assertEqual(step["if"], "needs.changes.outputs.render != 'false'")
        ci_required = jobs["ci-required"]
        self.assertEqual(ci_required["name"], "CI Required")
        self.assertEqual(
            ci_required["needs"],
            ["stack-gate", "changes", "foundation", "cluster", "bootstrap", "identity", "manifests"],
        )
        self.assertEqual(ci_required["if"], "${{ always() && !cancelled() && !github.event.deleted }}")

    def test_stack_ci_gate_and_retrigger_preserve_invariants(self):
        gate = workflow("_stack-ci-gate")
        self.assertEqual(list(gate["on"]), ["workflow_call"])
        self.assertEqual(gate["permissions"], {"contents": "read", "pull-requests": "read"})
        gate_text = (GITHUB / "workflows" / "_stack-ci-gate.yml").read_text(encoding="utf-8")
        self.assertNotIn("actions/checkout", gate_text)

        retrigger = workflow("stack-ci-retrigger")
        self.assertEqual(retrigger["on"]["pull_request"]["types"], ["edited", "labeled"])
        self.assertEqual(retrigger["permissions"], {"contents": "read", "pull-requests": "read"})
        self.assertEqual(retrigger["jobs"]["retrigger"]["env"]["TARGET_WORKFLOWS"], "validate.yml")

    def test_automatic_deploy_excludes_only_unrelated_infrastructure_inputs(self):
        paths = workflow("deploy")["on"]["push"]["paths"]
        for path in ("terraform/layers/00-foundation/**", "terraform/**/tests/**", "terraform/**/*.md"):
            self.assertGreater(paths.index("!" + path), paths.index("terraform/**"))
        for script in ("check_backup", "cleanup_bootstrap", "dr_reset", "validation_changes"):
            self.assertGreater(paths.index(f"!.github/scripts/{script}.py"), paths.index(".github/scripts/**"))
        for path in ("environments/production.json", "argocd/charts/pocket-id/pocket-host.txt",
                     "scripts/pocket.py", ".github/actions/**", ".github/workflows/deploy.yml",
                     ".github/workflows/reusable-deploy.yml"):
            self.assertIn(path, paths)

    def test_production_callers_are_pinned_to_production_and_main(self):
        mapping = {
            "deploy": ("deploy", "./.github/workflows/reusable-deploy.yml"),
            "destroy": ("destroy", "./.github/workflows/reusable-destroy.yml"),
            "disaster-recovery-reset": ("reset", "./.github/workflows/reusable-reset.yml"),
            "backup-pocket-id": ("backup", "./.github/workflows/reusable-backup.yml"),
            "pocket-id-enrollment": ("enrollment", "./.github/workflows/reusable-enrollment.yml"),
        }
        for name, (job_name, target) in mapping.items():
            job = workflow(name)["jobs"][job_name]
            self.assertEqual(job["uses"], target)
            self.assertEqual(job["with"]["profile"], "production")
            self.assertEqual(job["with"]["environment"], "production")
            self.assertEqual(job["with"]["target_ref"], "refs/heads/main")
            self.assertEqual(job["with"]["ci_tag"], "tag:ci")
        self.assertEqual(workflow("deploy")["on"]["push"]["branches"], ["main"])

    def test_recovery_test_is_isolated_to_recovery_test_environment_and_sha(self):
        data = workflow("recovery-test")
        self.assertEqual(list(data["on"]), ["workflow_dispatch"])
        self.assertEqual(data["concurrency"]["group"], "terraform-test")
        self.assertEqual(data["concurrency"]["queue"], "max")
        self.assertNotIn("terraform-deploy", str(data))
        for job_name, job in data["jobs"].items():
            self.assertEqual(job["with"]["profile"], "recovery-test", job_name)
            self.assertEqual(job["with"]["environment"], "recovery-test", job_name)
            self.assertEqual(job["with"]["target_ref"], "${{ github.sha }}", job_name)
            self.assertEqual(job["with"]["ci_tag"], "tag:test-ci", job_name)
        self.assertEqual(data["jobs"]["deploy"]["with"]["rebuild_image"], "false")

    def test_reusable_workflows_enforce_profile_environment_pair(self):
        for name in ("reusable-deploy", "reusable-destroy", "reusable-reset", "reusable-backup", "reusable-enrollment"):
            data = workflow(name)
            self.assertEqual(list(data["on"]), ["workflow_call"])
            for job_name, job in data["jobs"].items():
                self.assertEqual(job["environment"], "${{ inputs.environment }}", f"{name}.{job_name}")
                if job_name == "image":
                    continue
                self.assertIn("inputs.profile == 'production' && inputs.environment == 'production'", job["if"])
                self.assertIn("inputs.profile == 'recovery-test' && inputs.environment == 'recovery-test'", job["if"])

    def test_build_only_follows_preflight_and_uses_ssm_oidc(self):
        jobs = workflow("reusable-deploy")["jobs"]
        self.assertIn("inputs.rebuild_image", jobs["check_image"]["if"])
        self.assertIn("inputs.profile == 'production'", jobs["check_image"]["if"])
        self.assertEqual(jobs["check_image"]["steps"][-1]["uses"], "./.github/actions/prepare")
        image = jobs["image"]
        self.assertEqual(image["needs"], "check_image")
        self.assertEqual(image["permissions"], {"contents": "read", "id-token": "write"})
        self.assertIn("./.github/actions/aws", str(image))
        self.assertNotIn("actions/prepare", str(image))
        self.assertIn("ssm get-parameter", str(image))
        self.assertIn("needs.check_image.outputs.revision", image["steps"][0]["with"]["ref"])
        self.assertIn("needs.image.result == 'success'", jobs["deploy"]["if"])
        self.assertIn("!inputs.rebuild_image", jobs["deploy"]["if"])

    def test_deploy_order_and_gates(self):
        steps = workflow("reusable-deploy")["jobs"]["deploy"]["steps"]
        commands = [s.get("run", s.get("uses")) for s in steps]
        order = [
            "actions/prepare", "lifecycle.py start", "enrollment.py create", "apply cluster",
            "enrollment.py revoke", "actions/pocket", "apply bootstrap", "pocket_waf.py verify",
            "apply identity", "lifecycle.py enable",
        ]
        indices = [next(i for i, cmd in enumerate(commands) if part in cmd) for part in order]
        self.assertEqual(indices, sorted(indices))
        for index in indices[1:]:
            step = steps[index]
            condition = step["if"]
            if "revoke" in commands[index]:
                self.assertIn("always()", condition)
            elif "apply identity" in commands[index]:
                self.assertIn("steps.verify.outputs.approved", condition)
            else:
                self.assertIn("steps.prepare.outputs.allowed", condition)

        avail_index = next(i for i, cmd in enumerate(commands) if "hetzner_availability.py" in cmd)
        self.assertLess(avail_index, indices[1])
        avail_if = steps[avail_index]["if"]
        self.assertIn("inputs.profile == 'recovery-test'", avail_if)
        self.assertIn("steps.prepare.outputs.status != 'enabled'", avail_if)
        self.assertIn("steps.prepare.outputs.allowed == 'true'", avail_if)

    def test_destroy_order_and_preflight(self):
        commands = "\n".join(step.get("run", "") for step in workflow("reusable-destroy")["jobs"]["destroy"]["steps"])
        self.assertIn("for layer in identity bootstrap cluster", commands)
        self.assertEqual(
            re.findall(
                r"(?:preflight|begin-destroy|destroy (?:bootstrap|identity|cluster)|cleanup_bootstrap|finish-destroy)",
                commands,
            ),
            ["preflight", "begin-destroy", "destroy identity", "cleanup_bootstrap",
             "destroy bootstrap", "destroy cluster", "finish-destroy"],
        )

    def test_dr_reset_guards_and_order(self):
        caller = workflow("disaster-recovery-reset")
        inputs = caller["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"confirmation", "recovery"})
        self.assertEqual(inputs["confirmation"]["required"], "true")
        self.assertEqual(inputs["recovery"]["required"], "true")
        self.assertIn("inputs.confirmation == 'reset-dead-cluster'", caller["concurrency"]["group"])
        self.assertIn("inputs.recovery == 'verified'", caller["concurrency"]["group"])
        job = workflow("reusable-reset")["jobs"]["reset"]
        self.assertIn("inputs.confirmation == 'reset-dead-cluster'", job["if"])
        self.assertIn("inputs.recovery == 'verified'", job["if"])
        commands = [s.get("run", s.get("uses")) for s in job["steps"]]
        order = ["environment_profile.py github-env", "dr_reset.py check-inputs", "tailscale/github-action", "actions/aws", "dr_reset.py reset"]
        indices = [next(i for i, cmd in enumerate(commands) if part in cmd) for part in order]
        self.assertEqual(indices, sorted(indices))
        self.assertLess(indices[0], indices[1], "GITHUB_ENV is only visible in subsequent steps")

    def test_enrollment_warns_when_identity_fails_after_release(self):
        steps = workflow("reusable-enrollment")["jobs"]["enrollment"]["steps"]
        warning_steps = [s for s in steps if "failure()" in s.get("if", "") and "steps.verify.outputs.approved" in s.get("if", "")]
        self.assertEqual(len(warning_steps), 1)
        self.assertIn("publicly reachable", warning_steps[0]["run"])

    def test_all_remote_actions_are_pinned(self):
        for file in GITHUB.rglob("*.yml"):
            for action in re.findall(r"uses: ([^\s]+)", file.read_text(encoding="utf-8")):
                if action.startswith("./"):
                    if action.endswith(".yml"):
                        self.assertTrue((GITHUB.parent / action).exists(), action)
                    else:
                        self.assertTrue((GITHUB.parent / action / "action.yml").exists(), action)
                else:
                    self.assertRegex(action, r"@[0-9a-f]{40}$")

    def test_composite_actions_avoid_vars_and_yaml_anchors(self):
        for file in (GITHUB / "actions").rglob("action.yml"):
            text = file.read_text(encoding="utf-8")
            self.assertNotIn("vars.", text, f"Composite action {file} cannot reference vars context")
            self.assertIsNone(re.search(r":\s*[&*][A-Za-z0-9_-]+", text), f"Composite action {file} cannot use YAML anchors")

    def test_no_duplicated_aws_region_var_in_workflows(self):
        forbidden = (
            "vars.AWS_REGION",
            "vars.AWS_ACCOUNT_ID",
            "vars.AWS_IAM_ROLE",
            "vars.TF_STATE_BUCKET",
            "vars.BACKUP_BUCKET",
            "vars.TS_MAGICDNS_DOMAIN",
            "vars.POCKET_BACKUP_AGE_RECIPIENT",
        )
        for file in GITHUB.rglob("*.yml"):
            text = file.read_text(encoding="utf-8")
            for ref in forbidden:
                self.assertNotIn(ref, text, f"{file} should load static values from environments/<profile>.json")

    def test_environment_profile_github_env_runs_before_consuming_steps(self):
        exported_vars = set(environment_profile.format_github_env(environment_profile.load_profile("production"))) | set(
            environment_profile.format_github_env(
                environment_profile.load_profile("recovery-test"),
                revision="a" * 40,
            )
        )
        var_pattern = re.compile(
            r"(?:\$\{?(" + "|".join(re.escape(v) for v in sorted(exported_vars)) + r")\b"
            r"|env\.(" + "|".join(re.escape(v) for v in sorted(exported_vars)) + r")\b)"
        )
        consumer_actions = ("./.github/actions/aws", "./.github/actions/prepare", "./.github/actions/pocket")
        consumer_scripts = (
            "dr_reset.py",
            "lifecycle.py",
            "check_backup.py",
            "pocket_waf.py",
            "terraform_apply.py",
            "cleanup_bootstrap.py",
            "tailscale_enrollment.py",
            "backup-pocket-id.py",
        )

        checked_jobs = 0
        for file in sorted((GITHUB / "workflows").glob("*.yml")):
            data = yaml.load(file.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
            for job_name, job in (data.get("jobs") or {}).items():
                steps = job.get("steps") or []
                env_indices = [
                    idx
                    for idx, step in enumerate(steps)
                    if "environment_profile.py github-env" in step.get("run", "")
                ]
                if not env_indices:
                    continue
                checked_jobs += 1
                self.assertEqual(
                    len(env_indices),
                    1,
                    f"{file.name}:{job_name} should load environment_profile.py github-env in a single step",
                )
                env_idx = env_indices[0]
                env_step = steps[env_idx]
                env_run = env_step.get("run", "")
                non_empty_lines = [line.strip() for line in env_run.splitlines() if line.strip() and not line.strip().startswith("#")]
                self.assertEqual(
                    len(non_empty_lines),
                    1,
                    f"{file.name}:{job_name} step {env_idx} must not run additional commands after GITHUB_ENV export in the same step",
                )
                self.assertIsNone(
                    var_pattern.search(env_run),
                    f"{file.name}:{job_name} step {env_idx} cannot consume GITHUB_ENV variables in the same step",
                )
                for script in consumer_scripts:
                    self.assertNotIn(
                        script,
                        env_run,
                        f"{file.name}:{job_name} step {env_idx} cannot invoke {script} in the same step as github-env",
                    )

                for earlier_idx, earlier in enumerate(steps[:env_idx]):
                    earlier_run = earlier.get("run", "")
                    earlier_uses = earlier.get("uses", "")
                    earlier_text = yaml.safe_dump(earlier)
                    self.assertIsNone(
                        var_pattern.search(earlier_text),
                        f"{file.name}:{job_name} step {earlier_idx} consumes GITHUB_ENV variable before step {env_idx}",
                    )
                    self.assertNotIn(
                        earlier_uses,
                        consumer_actions,
                        f"{file.name}:{job_name} step {earlier_idx} ({earlier_uses}) runs before github-env step {env_idx}",
                    )
                    for script in consumer_scripts:
                        self.assertNotIn(
                            script,
                            earlier_run,
                            f"{file.name}:{job_name} step {earlier_idx} runs {script} before github-env step {env_idx}",
                        )
        self.assertGreaterEqual(checked_jobs, 6, "Expected to inspect workflows using environment_profile.py github-env")
