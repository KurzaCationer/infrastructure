import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import terraform_apply


def resource(address, actions):
    kind, name = address.split(".")[-2:]
    return {"address": address, "mode": "managed", "type": kind, "name": name,
            "change": {"actions": actions, "before": {"value": "private-value"}}}


def plan(*changes):
    return {"format_version": "1.2", "complete": True, "errored": False,
            "resource_changes": list(changes)}


class SavedPlanTests(unittest.TestCase):
    def setUp(self):
        self.cli = self.enterContext(patch.object(subprocess, "run"))
        self.enterContext(patch.object(terraform_apply.os, "umask"))

    def blocked(self, value):
        self.cli.reset_mock()
        self.cli.return_value.stdout = value if isinstance(value, bytes) else json.dumps(value)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaises(SystemExit) as error:
                terraform_apply.run("apply")
        self.assertNotIn("private-value", output.getvalue() + str(error.exception))
        self.assertEqual(self.commands(), ["plan", "show"])

    def commands(self):
        return [call.args[0][1] for call in self.cli.call_args_list]

    def test_allowed_changes_inspect_exact_saved_plan(self):
        changes = [resource("kubernetes_namespace_v1.pocket_id", [action])
                   for action in ("create", "update", "no-op")]
        changes.append(resource("terraform_data.tailscale_version", ["delete", "create"]))
        changes.append(resource("kubernetes_namespace_v1.showcase_portfolio_melanie", ["delete"]))
        changes.append(resource("kubernetes_secret_v1.argocd_oidc", ["create", "delete"]))
        changes.append(resource("kubernetes_config_map_v1_data.argocd_oidc", ["delete"]))
        self.cli.return_value.stdout = json.dumps(plan(*changes))
        terraform_apply.run("apply")
        self.assertEqual(self.commands(), ["plan", "show", "apply"])
        create, show, apply = self.cli.call_args_list
        self.assertIn("-out=deployment.tfplan", create.args[0])
        self.assertEqual(show.args[0], ["terraform", "show", "-json", "deployment.tfplan"])
        self.assertEqual(apply.args[0][-1], "deployment.tfplan")
        for call in (create, show, apply):
            self.assertTrue(call.kwargs["check"])
            self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["stdout"], subprocess.PIPE if call in (show, apply) else subprocess.DEVNULL)
        self.assertIn("-json", apply.args[0])

    def test_protected_resources(self):
        for address in (
            'module.cluster.module.control_planes["private-value"].hcloud_server.server',
            "kubernetes_namespace_v1.pocket_id",
            "aws_ssm_parameter.pocket_id_encryption",
            "aws_ssm_parameter.pocket_id_api",
            "bitwarden-secrets_secret.pocket_id_encryption",
            "bitwarden-secrets_secret.pocket_id_api",
            "pocketid_group.argocd_admins",
            "pocketid_client.argocd",
            "aws_ssm_parameter.argocd_client",
            "bitwarden-secrets_secret.argocd_client",
        ):
            for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
                with self.subTest(address=address, actions=actions):
                    self.blocked(plan(resource("terraform_data.ok", ["update"]), resource(address, actions)))

    def test_no_automatic_recreation_or_drift_deletion(self):
        for name in ("hcloud_server.node", "aws_ssm_parameter.pocket_id_encryption",
                     "pocketid_client.argocd"):
            create = plan(resource(name, ["create"]))
            with patch.dict(os.environ, STATUS="enabled"):
                self.blocked(create)
            self.blocked(dict(create, resource_drift=[resource(name, ["delete"])]))
            self.blocked(dict(create, resource_drift={}))
            terraform_apply.inspect_plan(create)

    def test_enabled_deployment_requires_server_and_protected_bootstrap(self):
        with (patch.dict(os.environ, STATUS="enabled", REBUILD="false"),
              patch.object(terraform_apply, "managed_resources", return_value={("unrelated", "ok")})):
            for layer in ("cluster", "01-cluster", "bootstrap", "02-bootstrap"):
                with patch.object(Path, "cwd", return_value=Path(layer)), self.assertRaises(SystemExit):
                    terraform_apply.check_state()
            for layer in ("identity", "03-identity"):
                with patch.object(Path, "cwd", return_value=Path(layer)):
                    terraform_apply.check_state()
        self.assertEqual(
            terraform_apply.LAYER_DIRS,
            {"cluster": "01-cluster", "bootstrap": "02-bootstrap", "identity": "03-identity"},
        )

    def test_invalid_plans(self):
        change = resource("terraform_data.invalid", ["update"])
        for invalid in (
            b"private-value", None, {}, [], {"format_version": "1.2"},
            dict(plan(), format_version="2.0"), dict(plan(), errored=True),
            dict(plan(), complete=False), dict(plan(), resource_changes={}),
            plan(None), plan({}), plan(dict(change, address="")), plan(dict(change, type=None)),
            plan(dict(change, change=None)), plan(dict(change, change={})),
            plan(resource("terraform_data.invalid", "delete")),
            plan(resource("terraform_data.invalid", ["private-value"])),
        ):
            with self.subTest(invalid=invalid):
                self.blocked(invalid)

    def test_inspection_failure(self):
        self.cli.side_effect = [subprocess.CompletedProcess([], 0),
                                subprocess.CalledProcessError(1, ["private-value"])]
        self.blocked(plan())

    def test_destroy_state_counts_only_managed_instances_including_modules(self):
        data = {"mode": "data", "instances": [{"attributes": {"token": "private-value"}}]}
        managed = {"mode": "managed", "type": "hcloud_server", "name": "node", "module": "module.cluster", "instances": []}
        for resources, expected in (([], False), ([data, managed], False),
                                    ([data, dict(managed, instances=[{}])], True)):
            self.cli.return_value.stdout = json.dumps({"version": 4, "resources": resources})
            self.assertEqual(terraform_apply.has_managed_resources(), expected)
        self.cli.return_value.stdout = b""
        self.assertFalse(terraform_apply.has_managed_resources())
        self.assertEqual(self.cli.call_args.args[0], ["terraform", "state", "pull"])
        self.assertEqual(self.cli.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(self.cli.call_args.kwargs["stdout"], subprocess.PIPE)

    def test_failed_or_unknown_state_is_never_empty(self):
        for raw in (b"private-value", b"{}", b'{"version":5,"resources":[]}',
                    b'{"version":4,"resources":[{"mode":"managed"}]}'):
            self.cli.return_value.stdout = raw
            with self.assertRaisesRegex(SystemExit, "Cannot inspect Terraform state"):
                terraform_apply.has_managed_resources()
        self.cli.side_effect = subprocess.CalledProcessError(1, ["private-value"])
        with self.assertRaisesRegex(SystemExit, "Terraform state failed"):
            terraform_apply.has_managed_resources()

    def test_preflight_refreshes_without_saving_or_applying_a_plan(self):
        with patch.object(terraform_apply, "has_managed_resources", return_value=True):
            terraform_apply.run("preflight")
        self.assertEqual(self.commands(), ["plan"])
        command = self.cli.call_args.args[0]
        self.assertIn("-destroy", command)
        self.assertIn("-refresh=true", command)
        self.assertFalse(any(arg.startswith("-out") for arg in command))
        self.assertEqual(self.cli.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_destroy_always_plans_destroy(self):
        with patch.object(terraform_apply, "has_managed_resources", side_effect=[True, False]):
            terraform_apply.run("destroy")
        self.assertEqual(self.commands(), ["plan", "apply"])
        self.assertIn("-destroy", self.cli.call_args_list[0].args[0])

    def test_unknown_operation(self):
        with self.assertRaises(SystemExit):
            terraform_apply.run("unknown")
        self.cli.assert_not_called()

    def test_apply_prints_redacted_error_summaries_only(self):
        events = "\n".join([
            json.dumps({"type": "diagnostic", "diagnostic": {
                "severity": "warning", "summary": "ignored-warning", "detail": "secret-val",
            }}),
            json.dumps({"type": "diagnostic", "diagnostic": {
                "severity": "error", "address": "pocketid_client.argocd",
                "summary": "Failed with token secret-val", "detail": "raw-body-must-not-print",
            }}),
            "not-json",
        ])
        self.cli.side_effect = subprocess.CalledProcessError(1, ["terraform"], output=events)
        err = io.StringIO()
        with (patch.dict(os.environ, BW_ACCESS_TOKEN="secret-val"),
              contextlib.redirect_stderr(err),
              self.assertRaises(SystemExit)):
            terraform_apply.terraform("apply", "deployment.tfplan")
        self.assertIn("Error: [pocketid_client.argocd] Failed with token [redacted]", err.getvalue())
        self.assertNotIn("secret-val", err.getvalue())
        self.assertNotIn("raw-body-must-not-print", err.getvalue())
        self.assertNotIn("ignored-warning", err.getvalue())
