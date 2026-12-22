import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cluster


class AccessTests(unittest.TestCase):
    def test_health_checks_cover_both_controllers(self):
        with patch.object(subprocess, "run") as run:
            cluster.check(Path("test"))
        commands = [call.args[0] for call in run.call_args_list]
        for namespace in ("external-dns", "external-dns-melanie", "pocket-id", "traefik"):
            self.assertTrue(any(namespace in command for command in commands))
        self.assertFalse(any("cnpg-system" in command for command in commands))
        self.assertTrue(all(call.kwargs["check"] for call in run.call_args_list))

    def test_refresh_failure_preserves_config(self):
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "admin config"
            target.write_bytes(b"existing")
            with (patch.dict(os.environ, TF_STATE_BUCKET="test", AWS_REGION="test"),
                  patch.object(subprocess, "run"), patch.object(cluster, "private_file"),
                  self.assertRaisesRegex(ValueError, "Empty kubeconfig")):
                cluster.fetch(target)
            self.assertEqual(target.read_bytes(), b"existing")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_test_ephemeral_uses_profile_json_and_single_zone_checks(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cluster.setting("TF_STATE_BUCKET", "test-ephemeral"), "kurza-recovery-test-tf-state")
            self.assertEqual(cluster.setting("AWS_REGION", "test-ephemeral"), "eu-central-1")
        with patch.object(subprocess, "run") as run:
            cluster.check(Path("test"), profile="test-ephemeral")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(any("external-dns" in command for command in commands))
        self.assertTrue(any("rehearsal-probe" in command for command in commands))
        self.assertFalse(any("external-dns-melanie" in command for command in commands))

    def test_test_ephemeral_fetch_isolates_tf_data_dir(self):
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "admin config"
            target.write_bytes(b"existing")
            with (patch.dict(os.environ, {"USERPROFILE": work, "HOME": work}, clear=True),
                  patch.object(subprocess, "run") as run,
                  patch.object(cluster, "private_file"),
                  self.assertRaisesRegex(ValueError, "Empty kubeconfig")):
                cluster.fetch(target, profile="test-ephemeral")
            init_env = run.call_args_list[0].kwargs["env"]
            self.assertIn("TF_DATA_DIR", init_env)
            self.assertIn("recovery-test-cluster", init_env["TF_DATA_DIR"])
