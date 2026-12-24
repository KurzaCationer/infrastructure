"""Exercise PR file selection without needing GitHub or a live checkout."""
import subprocess
import unittest
from unittest.mock import patch

from validation_changes import ALL, checks_for, select


class ValidationChangesTests(unittest.TestCase):
    def test_layer_inputs(self):
        for path, expected in {
            "terraform/layers/00-foundation/iam.tf": {"foundation"},
            "terraform/layers/01-cluster/.terraform.lock.hcl": {"cluster"},
            "images/build.sh": {"cluster"},
            "terraform/layers/02-bootstrap/tests/credentials.tftest.hcl": {"bootstrap", "manifests", "render"},
            "terraform/layers/03-identity/argocd.tf": {"identity"},
            "argocd/values/argocd.yaml": {"bootstrap", "manifests", "render"},
            "argocd/charts/pocket-id/pocket-host.txt": {"bootstrap", "manifests", "render"},
        }.items():
            self.assertEqual(checks_for(path), expected, path)
        for profile in ("production", "recovery-test"):
            self.assertEqual(checks_for(f"environments/{profile}.json"), ALL - {"foundation"})

    def test_render_dependencies_and_python_only_changes(self):
        for path in ("argocd/root/Chart.yaml", "argocd/charts/traefik/values.yaml",
                     ".github/scripts/pocket_waf.py", "scripts/pocket.py", "tests/check_manifests.py"):
            self.assertEqual(checks_for(path), {"manifests", "render"}, path)
        for path in ("tests/test_workflows.py", "scripts/setup-rehearsal-foundation.py",
                     ".github/scripts/dr_reset.py", ".github/actions/aws/action.yml", ".github/workflows/deploy.yml",
                     "pyproject.toml", ".github/actionlint.yaml"):
            self.assertEqual(checks_for(path), {"manifests"}, path)

    def test_shared_or_unknown_inputs_run_everything(self):
        for path in (".github/workflows/validate.yml", ".github/workflows/_stack-ci-gate.yml",
                     ".github/scripts/validation_changes.py",
                     ".github/actions/terraform/action.yml", ".gitattributes", "terraform/modules/new/main.tf"):
            self.assertEqual(checks_for(path), ALL, path)

    def test_documentation_only_needs_the_comparison(self):
        for path in ("README.md", "AGENTS.md", "GLOSSARY.md", "CODING_STANDARDS.md", "docs/adr/example.md"):
            self.assertEqual(checks_for(path), set(), path)

    @patch("validation_changes.subprocess.check_output")
    def test_moves_and_deletions_select_both_sides_of_the_pr_diff(self, git):
        git.side_effect = [
            "base\nhead\n",
            b"docs/odd\nname.md\0terraform/layers/01-cluster/old.tf\0terraform/layers/03-identity/new.tf\0",
        ]
        self.assertEqual(select("base", "head"), {"cluster", "identity"})
        git.assert_called_with(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD", "--"])

    @patch("validation_changes.print")
    @patch("validation_changes.subprocess.check_output")
    def test_unavailable_diff_or_stale_merge_checks_everything(self, git, warning):
        for result in (["other\nhead\n"], ["base\nother\n"], ["base\nhead\n", subprocess.CalledProcessError(1, "git")]):
            git.side_effect = result
            self.assertEqual(select("base", "head"), ALL)
            warning.assert_called_once()
            warning.reset_mock()
