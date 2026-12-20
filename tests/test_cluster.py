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
