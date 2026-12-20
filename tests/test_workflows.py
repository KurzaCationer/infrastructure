"""Check the workflow wiring that unit tests of the individual scripts cannot see."""
from pathlib import Path
import re
import unittest

import yaml


GITHUB = Path(__file__).resolve().parents[1] / ".github"


def workflow(name):
    return yaml.load((GITHUB / "workflows" / f"{name}.yml").read_text(), Loader=yaml.BaseLoader)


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
        self.assertIn("schedule", workflow("check-pocket-id-backup")["on"])
        validate = workflow("validate")
        self.assertEqual(validate["permissions"], {"contents": "read"})
        self.assertNotIn("merge_group", validate["on"])
        self.assertEqual(validate["on"]["push"]["branches"], ["gtmq_*"])
        self.assertIn("pull_request", validate["on"])
        self.assertNotIn("branches", validate["on"]["pull_request"] or {})
        self.assertNotIn("paths", validate["on"]["pull_request"] or {})
        self.assertEqual(validate["concurrency"]["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")
        self.assertEqual(validate["jobs"]["terraform"]["name"], "Validate ${{ matrix.name }}")
        self.assertEqual([item["name"] for item in validate["jobs"]["terraform"]["strategy"]["matrix"]["include"]],
                         ["foundation", "cluster", "bootstrap", "identity"])
        self.assertIn("manifests", validate["jobs"])

    def test_build_only_follows_preflight_and_uses_ssm_oidc(self):
        data = workflow("deploy")
        self.assertEqual(data["on"]["push"]["branches"], ["main"])
        jobs = data["jobs"]
        self.assertIn("inputs.rebuild_image", jobs["check_image"]["if"])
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
        steps = workflow("deploy")["jobs"]["deploy"]["steps"]
        commands = [s.get("run", s.get("uses")) for s in steps]
        order = ["actions/prepare", "lifecycle.py start", "enrollment.py create", "apply cluster",
                 "enrollment.py revoke", "actions/pocket", "apply bootstrap", "pocket_waf.py verify",
                 "apply identity", "lifecycle.py enable"]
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
        commands = "\n".join(step.get("run", "") for step in workflow("destroy")["jobs"]["destroy"]["steps"])
        self.assertIn("for layer in identity bootstrap cluster", commands)
        self.assertEqual(re.findall(r"(?:preflight|begin-destroy|destroy (?:bootstrap|identity|cluster)|cleanup_bootstrap|finish-destroy)",
                                    commands),
                         ["preflight", "begin-destroy", "destroy identity", "cleanup_bootstrap",
                          "destroy bootstrap", "destroy cluster", "finish-destroy"])

    def test_dr_reset_guards_and_order(self):
        data = workflow("disaster-recovery-reset")
        inputs = data["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"confirmation", "recovery"})
        self.assertEqual(inputs["confirmation"]["required"], "true")
        self.assertEqual(inputs["recovery"]["required"], "true")
        self.assertIn("inputs.confirmation == 'reset-dead-cluster'", data["concurrency"]["group"])
        self.assertIn("inputs.recovery == 'verified'", data["concurrency"]["group"])
        job = data["jobs"]["reset"]
        self.assertIn("inputs.confirmation == 'reset-dead-cluster'", job["if"])
        self.assertIn("inputs.recovery == 'verified'", job["if"])
        commands = [s.get("run", s.get("uses")) for s in job["steps"]]
        order = ["dr_reset.py check-inputs", "tailscale/github-action", "actions/aws", "dr_reset.py reset"]
        indices = [next(i for i, cmd in enumerate(commands) if part in cmd) for part in order]
        self.assertEqual(indices, sorted(indices))

    def test_enrollment_warns_when_identity_fails_after_release(self):
        steps = workflow("pocket-id-enrollment")["jobs"]["enrollment"]["steps"]
        warning_steps = [s for s in steps if "failure()" in s.get("if", "") and "steps.verify.outputs.approved" in s.get("if", "")]
        self.assertEqual(len(warning_steps), 1)
        self.assertIn("publicly reachable", warning_steps[0]["run"])

    def test_all_remote_actions_are_pinned(self):
        for file in GITHUB.rglob("*.yml"):
            for action in re.findall(r"uses: ([^\s]+)", file.read_text()):
                if action.startswith("./"):
                    self.assertTrue((GITHUB.parent / action / "action.yml").exists())
                else:
                    self.assertRegex(action, r"@[0-9a-f]{40}$")

    def test_composite_actions_avoid_vars_and_yaml_anchors(self):
        for file in (GITHUB / "actions").rglob("action.yml"):
            text = file.read_text(encoding="utf-8")
            self.assertNotIn("vars.", text, f"Composite action {file} cannot reference vars context")
            self.assertIsNone(re.search(r":\s*[&*][A-Za-z0-9_-]+", text), f"Composite action {file} cannot use YAML anchors")
