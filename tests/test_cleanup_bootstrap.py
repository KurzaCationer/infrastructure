"""Unit tests for .github/scripts/cleanup_bootstrap.py."""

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

    def test_deletes_root_ingress_and_proxygroup_in_order(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "crd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "customresourcedefinition.apiextensions.k8s.io/ok\n", "")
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
            ],
        )

    def test_skips_missing_crds_without_failing(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "crd" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(cleanup_bootstrap.subprocess, "run", side_effect=fake_run):
            cleanup_bootstrap.delete_resources(Path("/tmp/kubeconfig"))

        deletes = [cmd for cmd in calls if "delete" in cmd]
        self.assertEqual([(cmd[4], cmd[5]) for cmd in deletes], [("ingress", "argocd")])


if __name__ == "__main__":
    unittest.main()
