import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import yaml

from infrastructure_gate import transition
from terraform_apply import run
from terraform_changes import LAYERS, changed_paths, select


class ChangeSelectionTests(unittest.TestCase):
    def test_manifest_consumers(self):
        for path in ("values/argocd.yaml", "main.tf", "outputs.tf", ".terraform.lock.hcl",
                     "charts/argocd-root/Chart.yaml"):
            with self.subTest(path=path):
                paths = ["terraform/bootstrap/" + path]
                self.assertEqual(select(paths, "pull_request"), ({"bootstrap", "identity"}, False, True))
                self.assertEqual(select(paths, "push"), (set(LAYERS), True, False))
        fixture = ["terraform/bootstrap/tests/credentials.tftest.hcl"]
        self.assertEqual(select(fixture, "pull_request"), ({"bootstrap"}, False, True))
        self.assertEqual(select(fixture, "push"), (set(), False, False))
        for path in ("renovate.json", "argocd/values/external-dns.yaml", "scripts/restore-pocket-id.py",
                     ".github/workflows/pocket-id-enrollment.yml", ".github/scripts/check_manifests.py"):
            with self.subTest(path=path):
                self.assertEqual(select([path], "pull_request"), (set(), False, True))
                self.assertEqual(select([path], "push"), (set(), False, False))
        self.assertEqual(select([".github/workflows/terraform-layer.yml"], "pull_request"),
                         (set(LAYERS), False, True))
        docs = ["docs/setup.md", "argocd/README.md", "terraform/bootstrap/charts/app/README.md"]
        self.assertEqual(select(docs, "pull_request"), (set(), False, False))

    def test_superseding_push_reconciles_every_layer(self):
        for path in ("terraform/cluster/main.tf", "terraform/bootstrap/credentials.tf",
                     "terraform/identity/main.tf", ".github/scripts/terraform_apply.py",
                     ".github/workflows/terraform-deploy.yml",
                     ".github/actions/validate-terraform/action.yml"):
            with self.subTest(path=path):
                self.assertEqual(select([path], "push"), (set(LAYERS), True, False))

    def test_pr_checks_stay_selective(self):
        self.assertEqual(select(["terraform/identity/main.tf"], "pull_request"),
                         ({"identity"}, False, False))
        self.assertEqual(select(["terraform/bootstrap/charts/app/Chart.yaml"], "pull_request"),
                         ({"bootstrap", "identity"}, False, True))
        self.assertEqual(select(["terraform/cluster/tests/update-tailscale.sh"], "pull_request"),
                         ({"cluster"}, False, False))
        self.assertEqual(select([".github/scripts/test_terraform_changes.py"], "pull_request"),
                         (set(), False, True))
        self.assertEqual(select(["docs/setup.md"], "pull_request"), (set(), False, False))

    def test_no_deployment_for_tests_docs_or_unrelated_changes(self):
        paths = ["terraform/bootstrap/tests/credentials.tftest.hcl",
                 ".github/scripts/test_pocket_waf.py", ".github/scripts/check_manifests.py",
                 "terraform/cluster/README.md", "terraform/cluster/hcloud-init/build.sh",
                 "docs/setup.md", "argocd/applications/app.yaml", "scripts/backup-pocket-id.py"]
        self.assertEqual(select(paths, "push"), (set(), False, False))
        self.assertEqual(select([], "push"), (set(), False, False))
        self.assertEqual(select(paths + ["terraform/identity/main.tf"], "push"),
                         (set(LAYERS), True, False))

    def test_missing_history_and_full_runs(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="push", BASE_SHA="missing"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            self.assertIsNone(changed_paths())
        for event in ("push", "workflow_dispatch", "workflow_run"):
            with patch.dict(os.environ, GITHUB_EVENT_NAME=event, BASE_SHA=""):
                self.assertEqual(select(changed_paths(), event), (set(LAYERS), True, False))
        self.assertEqual(select(None, "pull_request"), (set(LAYERS), False, True))

    def test_blocked_lifecycle_states(self):
        variable = Mock()
        for state in (None, "false", "destroying"):
            variable.read.return_value = state
            self.assertFalse(transition("check-apply", variable))
            with self.assertRaises(RuntimeError):
                transition("require-apply", variable)
        variable.read.return_value = "true"
        self.assertTrue(transition("check-apply", variable))
        variable.read.return_value = "unknown"
        with self.assertRaises(RuntimeError):
            transition("check-apply", variable)
        variable.read.side_effect = OSError
        with self.assertRaises(OSError):
            transition("check-apply", variable)
        variable.write.assert_not_called()


def workflow(name):
    path = Path(__file__).resolve().parents[1] / "workflows" / f"{name}.yml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class DestroyTests(unittest.TestCase):
    def setUp(self):
        self.variable = Mock()
        self.variable.read.return_value = "true"
        self.enterContext(patch.dict(os.environ, CONFIRMATION="destroy", RECOVERY="verified",
                                     CONFIRMED_ATTEMPT="1", GITHUB_RUN_ATTEMPT="1"))

    def test_both_confirmations_and_fresh_checks_required(self):
        for invalid in ({"CONFIRMATION": "DESTROY"}, {"RECOVERY": ""}, {"RECOVERY": "yes"},
                        {"CONFIRMED_ATTEMPT": ""}, {"GITHUB_RUN_ATTEMPT": "2"}):
            with self.subTest(invalid=invalid), patch.dict(os.environ, invalid):
                with self.assertRaises(RuntimeError):
                    transition("begin-destroy", self.variable)
        for state in (None, "false", "invalid"):
            self.variable.read.return_value = state
            with self.assertRaises(RuntimeError):
                transition("require-preflight", self.variable)
        self.variable.write.assert_not_called()

    def test_restricted_identity_blocks_first_attempt_without_disabling_enrollment(self):
        transition("check-destroy", self.variable)
        transition("require-preflight", self.variable)
        with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(
                1, ["terraform"], stderr=b"403 private-value")) as cli, patch.object(os, "umask"):
            with self.assertRaisesRegex(SystemExit, "Terraform plan failed"):
                run("preflight")
            cli.assert_called_once()
            self.assertEqual(cli.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.variable.write.assert_not_called()
        transition("require-apply", self.variable)

    def test_interruption_retry_and_failed_final_write(self):
        for recovery in ("verified", "retire"):
            with self.subTest(recovery=recovery), patch.dict(os.environ, RECOVERY=recovery):
                variable = Mock()
                variable.read.return_value = "true"
                transition("check-destroy", variable)
                variable.write.assert_not_called()
                transition("begin-destroy", variable)
                variable.write.assert_called_once_with("destroying", exists=True)
                variable.read.return_value = "destroying"
                with self.assertRaises(RuntimeError):
                    transition("require-apply", variable)
                transition("require-preflight", variable)
                transition("begin-destroy", variable)
                transition("require-destroy", variable)
                variable.write.assert_called_once()
                variable.write.side_effect = [OSError, None]
                with self.assertRaises(OSError):
                    transition("finish-destroy", variable)
                transition("require-destroy", variable)
                transition("finish-destroy", variable)
                self.assertEqual(variable.write.call_args_list, [
                    call("destroying", exists=True), call("false", exists=True), call("false", exists=True)])

    def test_readiness_and_ordered_teardown_require_success(self):
        destroy = workflow("terraform-destroy")
        for name in ("confirmation", "recovery"):
            field = destroy["on"]["workflow_dispatch"]["inputs"][name]
            self.assertEqual((field["type"], field["required"]), ("string", "true"))
            self.assertIn(f"inputs.{name}", destroy["concurrency"]["group"])
        jobs = destroy["jobs"]
        self.assertIn("check-destroy", jobs["confirm"]["steps"][-1]["run"])
        preflight = jobs["preflight"]
        self.assertEqual(preflight["needs"], "confirm")
        self.assertCountEqual(preflight["strategy"]["matrix"]["layer"], LAYERS)
        self.assertEqual(preflight["with"], {"layer": "${{ matrix.layer }}", "operation": "preflight"})
        self.assertEqual(jobs["begin"]["needs"], ["confirm", "preflight"])
        begin = jobs["begin"]["steps"][-1]
        self.assertIn("begin-destroy", begin["run"])
        self.assertEqual(begin["env"]["CONFIRMED_ATTEMPT"], "${{ needs.confirm.outputs.attempt }}")
        previous = "begin"
        for layer in reversed(LAYERS):
            self.assertEqual(jobs[layer]["needs"], previous)
            self.assertEqual(jobs[layer]["uses"], preflight["uses"])
            self.assertEqual(jobs[layer]["with"], {"operation": "destroy", "layer": layer})
            previous = layer
        self.assertEqual(jobs["disable"]["needs"], "cluster")
        self.assertIn("finish-destroy", jobs["disable"]["steps"][-1]["run"])
        for name, job in jobs.items():
            if name != "confirm":
                self.assertNotIn("if", job)
            self.assertNotIn("continue-on-error", job)

    def test_partial_retry_skips_removed_dependencies_but_keeps_live_gate(self):
        steps = workflow("terraform-layer")["jobs"]["apply"]["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        self.assertIn("require-$OPERATION", steps[1]["run"])
        self.assertIn("check-state", by_id["state"]["run"])
        self.assertEqual(by_id["state"]["if"], "inputs.operation != 'apply'")
        tailnet = next(s for s in steps if s.get("uses", "").startswith("tailscale/"))
        for step in (tailnet, by_id["enrollment"], by_id["preflight"], by_id["apply"]):
            self.assertLess(steps.index(by_id["state"]), steps.index(step))
            self.assertIn("steps.state.outputs.populated != 'false'", step["if"])
        self.assertEqual(by_id["preflight"]["env"]["OPERATION"], "preflight")
        self.assertIn("inputs.operation == 'preflight'", by_id["preflight"]["if"])
        for name in ("apply", "enrollment"):
            self.assertIn("inputs.operation != 'preflight'", by_id[name]["if"])


class DeploymentWorkflowTests(unittest.TestCase):
    def test_only_eligible_calls_take_the_shared_lock(self):
        entry = workflow("terraform")
        self.assertNotIn("terraform-deploy", entry["concurrency"]["group"])
        deploy = entry["jobs"]["deploy"]
        self.assertEqual(deploy["needs"], "changes")
        self.assertEqual(deploy["uses"], "./.github/workflows/terraform-deploy.yml")
        for condition in ("needs.changes.outputs.deploy == 'true'", "github.event_name != 'pull_request'",
                          "github.ref == format(", "workflow_run.conclusion == 'success'",
                          "workflow_run.head_branch == github.event.repository.default_branch",
                          "workflow_run.head_repository.full_name == github.repository"):
            self.assertIn(condition, deploy["if"])
        for name in ("terraform-deploy", "hcloud-init", "pocket-id-enrollment", "terraform-destroy"):
            lock = workflow(name)["concurrency"]
            self.assertIn("terraform-deploy", lock["group"])
            self.assertEqual(lock["cancel-in-progress"], "false")
            self.assertEqual(lock.get("queue", "single"), "single")

    def test_one_revision_and_no_bypass_after_partial_failure(self):
        jobs = workflow("terraform-deploy")["jobs"]
        gate = jobs["gate"]
        source = next(step for step in gate["steps"] if step.get("id") == "source")
        self.assertEqual(source["with"]["ref"], "${{ github.ref }}")
        self.assertEqual(gate["outputs"]["revision"], "${{ steps.source.outputs.commit }}")
        self.assertIn("check-apply", gate["steps"][-1]["run"])
        validate = jobs["validate"]
        self.assertEqual(validate["needs"], "gate")
        self.assertIn("needs.gate.outputs.enabled == 'true'", validate["if"])
        self.assertEqual(validate["strategy"]["matrix"]["layer"], list(LAYERS))
        revision = "${{ needs.gate.outputs.revision }}"
        self.assertEqual(validate["steps"][0]["with"]["ref"], revision)
        previous = "validate"
        for layer in LAYERS:
            job = jobs[layer]
            self.assertEqual(job["needs"], ["gate", previous])
            self.assertNotIn("if", job)  # Default success() must propagate failure and skips.
            self.assertEqual(job["with"], {"revision": revision, "layer": layer})
            previous = layer
        steps = workflow("terraform-layer")["jobs"]["apply"]["steps"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ inputs.revision || github.sha }}")
        self.assertIn("require-$OPERATION", steps[1]["run"])
        apply = next(step for step in steps if step.get("id") == "apply")
        self.assertIn("terraform_apply.py", apply["run"])
        self.assertIn("steps.pocket.outputs.deferred != 'true'", apply["if"])
        self.assertIn("inputs.enrollment != 'restrict'", apply["if"])
