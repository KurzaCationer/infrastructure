"""Check the workflow wiring that unit tests of the individual scripts cannot see."""
from pathlib import Path
import re
import unittest

import yaml


GITHUB = Path(__file__).resolve().parents[1] / ".github"


def workflow(name):
    return yaml.load((GITHUB / "workflows" / f"{name}.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class WorkflowTests(unittest.TestCase):
    def test_mutations_queue_and_validation_has_no_cloud_identity(self):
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
        validate = workflow("validate")
        self.assertEqual(validate["permissions"], {"contents": "read"})
        self.assertNotIn("merge_group", validate["on"])
        self.assertEqual(validate["on"]["push"]["branches"], ["gtmq_*"])
        self.assertIn("pull_request", validate["on"])
        self.assertNotIn("branches", validate["on"]["pull_request"] or {})
        self.assertNotIn("paths", validate["on"]["pull_request"] or {})
        self.assertEqual(validate["concurrency"]["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")
        self.assertEqual(validate["jobs"]["terraform"]["name"], "Validate ${{ matrix.name }}")
        self.assertEqual(
            [item["name"] for item in validate["jobs"]["terraform"]["strategy"]["matrix"]["include"]],
            ["foundation", "cluster", "bootstrap", "identity"],
        )
        self.assertIn("manifests", validate["jobs"])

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
            self.assertEqual(job["with"]["profile"], "test-ephemeral", job_name)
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
                self.assertIn("inputs.profile == 'test-ephemeral' && inputs.environment == 'recovery-test'", job["if"])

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
        order = ["dr_reset.py check-inputs", "tailscale/github-action", "actions/aws", "dr_reset.py reset"]
        indices = [next(i for i, cmd in enumerate(commands) if part in cmd) for part in order]
        self.assertEqual(indices, sorted(indices))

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
