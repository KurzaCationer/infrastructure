"""Unit tests for scripts/check.py and static manifest contract checks."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_manifests

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check.py"
SPEC = importlib.util.spec_from_file_location("local_check_script", CHECK_SCRIPT)
assert SPEC and SPEC.loader
CHECK_MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CHECK_MOD
SPEC.loader.exec_module(CHECK_MOD)


class LocalCheckScriptTests(unittest.TestCase):
    def test_skips_missing_optional_tools_unless_strict(self):
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(CHECK_MOD.shutil, "which", return_value=None),
            patch.object(
                CHECK_MOD.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["python"], 0),
            ) as run,
        ):
            self.assertEqual(CHECK_MOD.main([]), 0)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(CHECK_MOD.main(["--strict"]), 1)

    def test_runs_all_installed_linters_and_propagates_failure(self):
        commands: list[list[str]] = []

        def fake_which(name: str) -> str | None:
            return f"/usr/bin/{name}" if name in {"ruff", "pyright", "shellcheck", "actionlint"} else None

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            code = 1 if cmd[0].endswith("pyright") else 0
            return subprocess.CompletedProcess(cmd, code)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(CHECK_MOD.shutil, "which", side_effect=fake_which),
            patch.object(CHECK_MOD.subprocess, "run", side_effect=fake_run),
        ):
            rc = CHECK_MOD.main([])

        self.assertEqual(rc, 1)
        self.assertEqual(len(commands), 5)
        self.assertIn("unittest", commands[0])
        self.assertEqual(commands[1][1:], ["check", ".github/scripts", "scripts", "tests"])
        self.assertEqual(commands[2][0], "/usr/bin/pyright")
        self.assertEqual(commands[3][1:], list(CHECK_MOD.SHELL_SCRIPTS))
        self.assertEqual(commands[4][0], "/usr/bin/actionlint")

    def test_terraform_flag_runs_fmt_and_all_layers(self):
        commands: list[list[str]] = []

        def fake_which(name: str) -> str | None:
            return "/usr/bin/terraform" if name == "terraform" else None

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(CHECK_MOD.shutil, "which", side_effect=fake_which),
            patch.object(CHECK_MOD.subprocess, "run", side_effect=fake_run),
        ):
            rc = CHECK_MOD.main(["--terraform"])

        self.assertEqual(rc, 0)
        tf_cmds = [cmd for cmd in commands if cmd[0] == "/usr/bin/terraform"]
        self.assertEqual(tf_cmds[0][1:], ["fmt", "-check", "-recursive", "terraform"])
        for layer in ("00-foundation", "01-cluster", "02-bootstrap", "03-identity"):
            self.assertTrue(any(f"-chdir=terraform/layers/{layer}" in cmd and "validate" in cmd for cmd in tf_cmds))
            self.assertTrue(any(f"-chdir=terraform/layers/{layer}" in cmd and "test" in cmd for cmd in tf_cmds))

    def test_python_cmd_uses_uv_when_pyyaml_missing(self):
        with (
            patch.object(CHECK_MOD.importlib.util, "find_spec", return_value=None),
            patch.object(CHECK_MOD.shutil, "which", return_value="/usr/bin/uv"),
        ):
            self.assertEqual(
                CHECK_MOD.python_cmd_with_yaml("-m", "unittest"),
                ["/usr/bin/uv", "run", "--no-project", "--with", "pyyaml", "python", "-m", "unittest"],
            )


class StaticManifestContractTests(unittest.TestCase):
    def test_gateway_api_kustomization_contract(self):
        check_manifests.check_gateway_api_kustomization()
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "kustomization.yaml.tpl"
            bad.write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - https://example.com/experimental-install.yaml\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "standard-install.yaml"):
                check_manifests.check_gateway_api_kustomization(bad)

    def test_root_application_finalizers_allowlist_contract(self):
        check_manifests.check_root_application_finalizers()
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "unlisted.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\n"
                "kind: Application\n"
                "metadata:\n"
                "  name: unlisted-app\n"
                "  namespace: argocd\n"
                "spec:\n"
                "  project: default\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "unlisted-app"):
                check_manifests.check_root_application_finalizers(tdir, allowlist=frozenset())

            (tdir / "unlisted.yaml").write_text(
                "apiVersion: argoproj.io/v1alpha1\n"
                "kind: Application\n"
                "metadata:\n"
                "  name: finalized-app\n"
                "  namespace: argocd\n"
                "  finalizers:\n"
                "  - resources-finalizer.argocd.argoproj.io\n"
                "spec:\n"
                "  project: default\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "stale-app"):
                check_manifests.check_root_application_finalizers(tdir, allowlist=frozenset({"stale-app"}))


if __name__ == "__main__":
    unittest.main()
