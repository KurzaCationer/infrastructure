import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lifecycle
import pocket_waf
import tailscale_enrollment as node
import terraform_apply


class DeploymentTests(unittest.TestCase):
    def test_only_enabled_deployments_accept_pushes(self):
        for state in lifecycle.STATES:
            self.assertEqual(lifecycle.admit("deploy", state, False), state == "enabled")
            self.assertFalse(lifecycle.admit("deploy", state, False, True))
            self.assertFalse(lifecycle.admit("destroy", state, False))
            self.assertFalse(lifecycle.admit("release", state, False))

    def test_manual_install_and_retry(self):
        for state in lifecycle.STATES:
            self.assertEqual(lifecycle.admit("deploy", state, True), state != "destroying")
            self.assertEqual(lifecycle.admit("deploy", state, True, True),
                             state in {"disabled", "installing"})
            self.assertEqual(lifecycle.admit("release", state, True), state == "enabled")
            self.assertEqual(lifecycle.admit("destroy", state, True), state != "disabled")

    def test_first_install_and_interrupted_destroy(self):
        marker = None

        def fake_s3(verb, *args):
            nonlocal marker
            if verb == "list-objects-v2":
                return json.dumps({"Contents": [{"Key": lifecycle.KEY}]} if marker else {})
            if verb == "put-object":
                marker = Path(args[-1]).read_text()
            elif verb == "get-object":
                assert marker is not None
                Path(args[-1]).write_text(marker)

        with patch.object(lifecycle, "aws", side_effect=fake_s3):
            self.assertEqual(lifecycle.read(), "disabled")
            for event, expected in [("start", "installing"), ("enable", "enabled"),
                                    ("begin-destroy", "destroying"), ("begin-destroy", "destroying"),
                                    ("finish-destroy", "disabled")]:
                lifecycle.transition(event)
                self.assertEqual(marker, expected)
                if marker == "destroying":
                    with self.assertRaises(SystemExit):
                        lifecycle.transition("start")
            with self.assertRaises(SystemExit):
                lifecycle.transition("enable")
            marker = "unexpected"
            with self.assertRaises(SystemExit):
                lifecycle.read()

    def test_partial_install_can_resume_but_cannot_build_over_existing_state(self):
        with (patch.dict(os.environ, STATUS="installing", REBUILD="true"),
              patch.object(terraform_apply.Path, "cwd", return_value=Path("cluster")),
              patch.object(terraform_apply, "managed_resources", return_value={("hcloud_server", "node")})):
            with self.assertRaisesRegex(SystemExit, "empty cluster"):
                terraform_apply.check_state()
            os.environ["REBUILD"] = "false"
            terraform_apply.check_state()

    def test_maintenance_coalesces_pushes_and_requires_matching_session(self):
        uid = "12345678-1234-1234-1234-123456789123"
        marker = f"maintenance:42:{uid}"
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "output"
            with (
                patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main",
                           GITHUB_OUTPUT=str(output), GITHUB_RUN_ATTEMPT="1",
                           CONFIRMATION="destroy", RECOVERY="verified", CLAIM_UID=uid, GITHUB_RUN_ID="42",
                           MAINTENANCE_RUN="", REBUILD="false"),
                patch.object(lifecycle, "read", return_value="enabled") as read,
                patch.object(lifecycle, "write") as write,
            ):
                lifecycle.transition("pause")
                write.assert_called_once_with(marker)
                read.return_value = marker
                lifecycle.check("deploy")
                write.assert_called_with(marker + ":pending")
                read.return_value += ":pending"
                write.reset_mock()
                lifecycle.check("deploy")
                self.assertIn("allowed=false", output.read_text())

                os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
                for operation in ("deploy", "destroy", "release", "pause", "adopt"):
                    with self.assertRaises(SystemExit):
                        lifecycle.check(operation)
                os.environ["MAINTENANCE_RUN"] = "41"
                with self.assertRaises(SystemExit):
                    lifecycle.check("deploy")
                os.environ["MAINTENANCE_RUN"] = "42"
                with patch.dict(os.environ, CLAIM_UID="wrong"), self.assertRaises(SystemExit):
                    lifecycle.check("release")

                lifecycle.check("restrict")
                lifecycle.check("release")
                write.assert_not_called()
                lifecycle.check("deploy")
                write.assert_called_once_with("enabled")
                self.assertTrue(output.read_text().endswith("allowed=true\nstatus=enabled\n"))
                read.return_value = marker
                lifecycle.check("deploy")
                self.assertTrue(output.read_text().endswith("allowed=false\nstatus=enabled\n"))

    def test_stale_dispatch_blocked_before_mutations(self):
        with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                        GITHUB_RUN_ATTEMPT="2", CONFIRMATION="destroy", RECOVERY="retire"):
            for action in ("deploy", "destroy", "pause", "release"):
                with self.assertRaisesRegex(SystemExit, "fresh manual"):
                    lifecycle.check(action)
            with patch.dict(os.environ, CONFIRMATION="DESTROY"), self.assertRaisesRegex(SystemExit, "exactly"):
                lifecycle.check("destroy")
        listing = {"Contents": [{"Key": lifecycle.KEY, "LastModified": "2026-03-10T12:00:00Z"}]}
        with (patch.dict(os.environ, GITHUB_REPOSITORY="owner/repo", GITHUB_RUN_ID="12"),
              patch.object(lifecycle, "aws", return_value=json.dumps(listing)),
              patch.object(lifecycle.subprocess, "check_output", return_value="2026-03-10T11:59:00Z"),
              self.assertRaisesRegex(SystemExit, "changed since dispatch")):
            lifecycle.read(require_fresh=True)

    def test_installing_allows_restriction_only(self):
        self.assertTrue(lifecycle.admit("restrict", "installing", True))
        for operation in ("pause", "release", "adopt"):
            self.assertFalse(lifecycle.admit(operation, "installing", True))

    def test_destroy_skips_empty_and_rejects_residual_resources(self):
        with patch.object(terraform_apply, "has_managed_resources", return_value=False), \
                patch.object(terraform_apply, "terraform") as cli:
            terraform_apply.run("destroy")
            cli.assert_not_called()
        with patch.object(terraform_apply, "has_managed_resources", return_value=True), \
                patch.object(terraform_apply, "terraform"), self.assertRaises(SystemExit):
            terraform_apply.run("destroy")

    def test_failed_probe_prevents_publication(self):
        with patch.object(pocket_waf.subprocess, "run") as curl:
            curl.return_value.returncode = 0
            curl.return_value.stdout = "200"
            with self.assertRaises(SystemExit):
                pocket_waf.probe("setup", "403")

    def test_node_credential_is_scoped_and_single_use(self):
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "outputs"
            with (patch.dict(os.environ, GITHUB_OUTPUT=str(output), TS_NODE_CLIENT_ID="id",
                             TS_NODE_AUDIENCE="a/b", ACTIONS_ID_TOKEN_REQUEST_URL="https://test?x=y",
                             ACTIONS_ID_TOKEN_REQUEST_TOKEN="token"),
                  patch.object(node, "request", side_effect=[{"value": "jwt"}, {"access_token": "oauth"},
                                                          {"id": "id", "key": "fake"}]) as api):
                node.main("create")
                self.assertIn("audience=a%2Fb", api.call_args_list[0].args[0])
                device = api.call_args.args[3]["capabilities"]["devices"]["create"]
                self.assertEqual(device["tags"], ["tag:kurza-cluster"])
                self.assertFalse(device["reusable"])
                self.assertEqual(output.read_text(), "key_id=id\nauth_key=fake\n")
