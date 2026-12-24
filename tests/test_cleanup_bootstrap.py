"""Unit tests for .github/scripts/cleanup_bootstrap.py."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import cleanup_bootstrap


class CleanupBootstrapTests(unittest.TestCase):
    def test_skips_when_bootstrap_state_is_empty(self):
        with (
            patch.object(cleanup_bootstrap, "bootstrap_has_resources", return_value=False),
            patch.object(cleanup_bootstrap, "fetch_kubeconfig", side_effect=AssertionError),
            patch.object(cleanup_bootstrap, "delete_resources", side_effect=AssertionError),
        ):
            self.assertEqual(cleanup_bootstrap.main([]), 0)

    def test_deletes_root_ingress_proxygroup_and_eso_in_order_when_eso_running(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "crd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "customresourcedefinition.apiextensions.k8s.io/ok\n", "")
            if "deployment" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "1", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(cleanup_bootstrap.subprocess, "run", side_effect=fake_run):
            cleanup_bootstrap.delete_resources(Path("/tmp/kubeconfig"))

        deletes = [cmd for cmd in calls if "delete" in cmd]
        self.assertEqual(
            [(cmd[4], cmd[5]) for cmd in deletes],
            [
                ("application.argoproj.io", "infrastructure"),
                ("ingress", "argocd"),
                ("proxygroup.tailscale.com", "argocd-ingress"),
                ("externalsecrets.external-secrets.io", "--all"),
                ("validatingwebhookconfiguration", "externalsecret-validate"),
                ("validatingwebhookconfiguration", "secretstore-validate"),
            ],
        )

    def test_clears_orphaned_eso_finalizers_after_removing_webhooks_when_eso_absent(self):
        calls = []
        orphan_list = {
            "items": [
                {
                    "metadata": {
                        "namespace": "pocket-id",
                        "name": "pocket-id",
                        "finalizers": [cleanup_bootstrap.ESO_FINALIZER],
                    }
                },
                {
                    "metadata": {
                        "namespace": "tailscale",
                        "name": "tailscale-operator-oauth",
                        "finalizers": [cleanup_bootstrap.ESO_FINALIZER, "other/finalizer"],
                    }
                },
            ]
        }

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "crd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "customresourcedefinition.apiextensions.k8s.io/ok\n", "")
            if "deployment" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[3:5] == ["get", cleanup_bootstrap.ESO_CRD]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(orphan_list), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(cleanup_bootstrap.subprocess, "run", side_effect=fake_run):
            cleanup_bootstrap.delete_resources(Path("/tmp/kubeconfig"))

        mutations = [cmd for cmd in calls if cmd[3] in {"delete", "patch"}]
        self.assertEqual(
            [(cmd[3], cmd[4], cmd[5]) for cmd in mutations],
            [
                ("delete", "application.argoproj.io", "infrastructure"),
                ("delete", "ingress", "argocd"),
                ("delete", "proxygroup.tailscale.com", "argocd-ingress"),
                ("delete", "validatingwebhookconfiguration", "externalsecret-validate"),
                ("delete", "validatingwebhookconfiguration", "secretstore-validate"),
                ("patch", "externalsecrets.external-secrets.io", "pocket-id"),
                ("patch", "externalsecrets.external-secrets.io", "tailscale-operator-oauth"),
                ("delete", "externalsecrets.external-secrets.io", "--all"),
            ],
        )
        patches = [cmd for cmd in mutations if cmd[3] == "patch"]
        self.assertEqual(json.loads(patches[0][-1]), {"metadata": {"finalizers": []}})
        self.assertEqual(json.loads(patches[1][-1]), {"metadata": {"finalizers": ["other/finalizer"]}})

    def test_skips_missing_crds_without_failing(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "crd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "deployment" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(cleanup_bootstrap.subprocess, "run", side_effect=fake_run):
            cleanup_bootstrap.delete_resources(Path("/tmp/kubeconfig"))

        deletes = [cmd for cmd in calls if "delete" in cmd]
        self.assertEqual(
            [(cmd[4], cmd[5]) for cmd in deletes],
            [
                ("ingress", "argocd"),
                ("validatingwebhookconfiguration", "externalsecret-validate"),
                ("validatingwebhookconfiguration", "secretstore-validate"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
