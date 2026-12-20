import json
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ssh = runpy.run_path(str(ROOT / "scripts/check-tailscale-ssh.py"))
HOST = "node.example.ts.net"
KEY = "ssh-ed25519 AAAA"
INVOCATION = "a" * 32


class TailscaleSSHTests(unittest.TestCase):
    def setUp(self):
        self.peer = {
            "DNSName": HOST + ".", "Tags": ["tag:kurza-cluster"], "Online": True,
            "TailscaleIPs": ["100.64.1.2"], "sshHostKeys": [KEY],
        }
        self.status = {"BackendState": "Running", "Self": {}, "Peer": {"node": self.peer}}

    def test_require_exact_identity_and_peer(self):
        for tags, ci in [([], True), (["tag:ci"], False), (["tag:ci", "tag:other"], True)]:
            with self.subTest(tags=tags, ci=ci), self.assertRaises(SystemExit):
                ssh["target"]({**self.status, "Self": {"Tags": tags}}, HOST, ci)
        for change in ({"DNSName": "other."}, {"Tags": []}, {"Online": False},
                       {"sshHostKeys": []}, {"sshHostKeys": [KEY + "\n* other"]},
                       {"TailscaleIPs": ["192.0.2.1"]}):
            with self.subTest(change=change), self.assertRaises(SystemExit):
                peer = {**self.peer, **change}
                ssh["target"]({**self.status, "Peer": {"node": peer}}, HOST, False)

    def test_fresh_session_and_host_key(self):
        def connect(cmd, *, cwd, **options):
            self.assertEqual(cmd[:3], ["ssh", "-F", "none"])
            for value in ("root@100.64.1.2", "BatchMode=yes", "PreferredAuthentications=none",
                          "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=none",
                          "UserKnownHostsFile=known_hosts"):
                self.assertIn(value, cmd)
            self.assertTrue(options["check"])
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            self.assertEqual(Path(cwd, "known_hosts").read_text(), f"100.64.1.2 {KEY}\n")
            return subprocess.CompletedProcess(cmd, 0, f"0\n{INVOCATION}\n")

        self.status["Self"]["Tags"] = ["tag:ci"]
        with patch("subprocess.check_output", return_value=json.dumps(self.status)), \
                patch("subprocess.run", side_effect=connect) as run:
            self.assertEqual(ssh["probe"](HOST, True, "b" * 32), INVOCATION)
            self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
            with self.assertRaisesRegex(SystemExit, "has not restarted"):
                ssh["probe"](HOST, True, INVOCATION)

    def test_fail_closed(self):
        with patch("subprocess.check_output", return_value=json.dumps(self.status)), \
                patch("subprocess.run") as run:
            for output in ("", "0\n", "0\ninvalid\n", f"1000\n{INVOCATION}\n"):
                run.return_value.stdout = output
                with self.subTest(output=output), self.assertRaises(SystemExit):
                    ssh["probe"](HOST, False, None)
            run.side_effect = subprocess.CalledProcessError(255, "ssh")
            with self.assertRaises(subprocess.CalledProcessError):
                ssh["probe"](HOST, False, None)
            self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
