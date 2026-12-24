"""Unit tests for the shared Pocket ID library (scripts/pocket.py) used by backup and restore."""

import io
import json
import subprocess
import tarfile
import unittest
from unittest.mock import patch

from pocket_fixtures import GROUP_ID, HEALTHCHECK, FakeKubectl, PocketTestCase, create_sample_sqlite, pocket

ROOT_AUTO = {"prune": True, "selfHeal": True}
APP_AUTO = {"enabled": True, "prune": False, "selfHeal": True}


def sync_patch(app, automated):
    return ("patch", "argocd", f"application/{app}", {"spec": {"syncPolicy": {"automated": automated}}})


STOP_EVENTS = [
    ("-n", "argocd", "get", "application", "infrastructure"),
    ("-n", "argocd", "get", "application", "pocket-id"),
    ("-n", "pocket-id", "get", "deployment", "pocket-id"),
    sync_patch("infrastructure", None),
    sync_patch("pocket-id", None),
    ("-n", "pocket-id", "scale", "deployment/pocket-id", "--replicas=0"),
    ("-n", "pocket-id", "get", "pods", "-l", "app=pocket-id"),
]
RESUME_EVENTS = [
    ("-n", "pocket-id", "scale", "deployment/pocket-id", "--replicas=1"),
    sync_patch("pocket-id", APP_AUTO),
    sync_patch("infrastructure", ROOT_AUTO),
    ("-n", "pocket-id", "rollout", "status", "deployment/pocket-id", "--timeout=300s"),
    HEALTHCHECK,
]


def quiesce_kubectl():
    return FakeKubectl({
        ("-n", "argocd", "get", "application", "infrastructure"): {"spec": {"syncPolicy": {"automated": ROOT_AUTO}}},
        ("-n", "argocd", "get", "application", "pocket-id"): {"spec": {"syncPolicy": {"automated": APP_AUTO}}},
        ("-n", "pocket-id", "get", "deployment", "pocket-id"): {"spec": {"replicas": 1}},
        ("-n", "pocket-id", "get", "pods", "-l", "app=pocket-id"): [{"items": []}],
    })


def gh(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["gh"], returncode, stdout=stdout, stderr=stderr)


class VolumeTests(PocketTestCase):
    def test_safe_extract_blocks_unsafe_members(self):
        cases = (("../escaped.txt", None, "Unsafe path"), ("link", "/etc/passwd", "special"))
        for i, (name, link_target, pattern) in enumerate(cases):
            archive = self.tmp / f"bad-{i}.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo(name)
                if link_target:
                    info.type, info.linkname = tarfile.SYMTYPE, link_target
                    tar.addfile(info)
                else:
                    info.size = 4
                    tar.addfile(info, io.BytesIO(b"boom"))
            with self.subTest(member=name), self.assertRaisesRegex(pocket.MaintenanceError, pattern):
                pocket.safe_extract_tar(archive, self.tmp / "out")
        self.assertFalse((self.tmp / "escaped.txt").exists())

    def test_inspect_sqlite_databases_valid_and_corrupt(self):
        good, empty, corrupt = self.tmp / "good", self.tmp / "empty", self.tmp / "corrupt"
        for folder in (good, empty, corrupt):
            folder.mkdir()
        create_sample_sqlite(good / "pocket-id.db", user_count=2)
        db, = pocket.inspect_sqlite_databases(good)
        self.assertEqual((db["integrity"], db["user_count"], db["argocd_admins_group_id"]), ("ok", 2, GROUP_ID))
        with self.assertRaisesRegex(pocket.MaintenanceError, "No SQLite database"):
            pocket.inspect_sqlite_databases(empty)
        (corrupt / "pocket-id.db").write_bytes(pocket.SQLITE_HEADER + b"\xff" * 4096)
        with self.assertRaises(pocket.MaintenanceError):
            pocket.inspect_sqlite_databases(corrupt)

    def test_quiesce_pauses_both_layers_and_resumes_on_error(self):
        k = quiesce_kubectl()
        with self.assertRaisesRegex(RuntimeError, "simulated copy error"), pocket.quiesce_pocket_id(k):
            raise RuntimeError("simulated copy error")
        self.assertEqual(k.events, STOP_EVENTS + RESUME_EVENTS)

    def test_uncertain_install_does_not_restart_or_enable_sync(self):
        k = quiesce_kubectl()
        with self.assertRaisesRegex(pocket.MaintenanceError, "remains stopped"), pocket.quiesce_pocket_id(k) as p:
            p.safe_to_resume = False
            raise RuntimeError("lost connection")
        self.assertEqual(k.events, STOP_EVENTS)


class MaintenanceTests(PocketTestCase):
    def test_dispatch_watches_with_compact_interval_when_tty(self):
        with (
            patch.object(pocket.sys.stdout, "isatty", return_value=True),
            patch.object(pocket.subprocess, "run", side_effect=[gh(stdout="101\n"), gh()]) as run,
        ):
            pocket.dispatch_and_watch_enrollment("owner/repo", action="release", claim_uid="one")
        request = run.call_args_list[0]
        self.assertIn("repos/owner/repo/actions/workflows/pocket-id-enrollment.yml/dispatches", request.args[0])
        self.assertEqual(json.loads(request.kwargs["input"]),
                         {"ref": "main", "inputs": {"action": "release", "claim_uid": "one", "maintenance_run": ""}})
        self.assertEqual(
            run.call_args.args[0],
            ["gh", "run", "watch", "101", "--repo", "owner/repo", "--exit-status", "--compact", "-i", "10"],
        )

    def test_dispatch_polls_concisely_when_not_tty(self):
        responses = [
            gh(stdout="101\n"),
            gh(stdout=json.dumps({"status": "queued", "conclusion": ""})),
            gh(stdout=json.dumps({"status": "in_progress", "conclusion": ""})),
            gh(stdout=json.dumps({"status": "in_progress", "conclusion": ""})),
            gh(stdout=json.dumps({"status": "completed", "conclusion": "success"})),
        ]
        captured = io.StringIO()
        with (
            patch.object(pocket.sys, "stdout", captured),
            patch.object(pocket.subprocess, "run", side_effect=responses) as run,
            patch.object(pocket.time, "sleep") as sleep,
        ):
            run_id = pocket.dispatch("owner/repo", "recovery-test.yml", ref="main", action="deploy")

        self.assertEqual(run_id, "101")
        self.assertEqual(run.call_count, 5)
        for call in run.call_args_list[1:]:
            self.assertEqual(
                call.args[0],
                ["gh", "run", "view", "101", "--repo", "owner/repo", "--json", "status,conclusion"],
            )
        self.assertEqual([c.args for c in sleep.call_args_list], [(15,), (15,), (15,)])
        lines = [line for line in captured.getvalue().splitlines() if line.strip()]
        self.assertEqual(
            lines,
            [
                "Watching recovery-test.yml run 101 in owner/repo",
                "recovery-test.yml run 101: queued",
                "recovery-test.yml run 101: in_progress",
                "recovery-test.yml run 101: completed (success)",
            ],
        )

    def test_dispatch_non_tty_fails_on_non_success_conclusion(self):
        responses = [
            gh(stdout="101\n"),
            gh(stdout=json.dumps({"status": "completed", "conclusion": "failure"})),
        ]
        with (
            patch.object(pocket.sys.stdout, "isatty", return_value=False),
            patch.object(pocket.subprocess, "run", side_effect=responses),
            self.assertRaisesRegex(pocket.MaintenanceError, "failure"),
        ):
            pocket.dispatch("owner/repo", "recovery-test.yml", ref="main", action="deploy")

    def test_maintenance_resumes_only_after_success(self):
        with patch.object(pocket, "dispatch", return_value="101") as dispatch:
            with pocket.maintenance("repo", "one") as owner:
                self.assertEqual(owner, "101")
            self.assertEqual([c.args + (c.kwargs,) for c in dispatch.call_args_list], [
                ("repo", "pocket-id-enrollment.yml", {"action": "pause", "claim_uid": "one", "maintenance_run": ""}),
                ("repo", "deploy.yml", {"maintenance_run": "101"}),
            ])
            dispatch.reset_mock()
            with self.assertRaises(KeyboardInterrupt), pocket.maintenance("repo", "one"):
                raise KeyboardInterrupt
            self.assertEqual(dispatch.call_count, 1)

    def test_dispatch_retries_transient_404_on_watch_without_redispatching(self):
        tty_responses = [
            gh(stdout="101\n"),
            gh(1, stderr="HTTP 404: Not Found (https://api.github.com/repos/owner/repo/actions/runs/101)"),
            gh(0),
        ]
        with (
            patch.object(pocket.sys.stdout, "isatty", return_value=True),
            patch.object(pocket.subprocess, "run", side_effect=tty_responses) as run,
            patch.object(pocket.time, "sleep") as sleep,
        ):
            run_id = pocket.dispatch("owner/repo", "recovery-test.yml", ref="main", action="backup")
        self.assertEqual(run_id, "101")
        self.assertEqual(run.call_count, 3)
        expected_watch = ["gh", "run", "watch", "101", "--repo", "owner/repo", "--exit-status", "--compact", "-i", "10"]
        self.assertEqual(run.call_args_list[1].args[0], expected_watch)
        self.assertEqual(run.call_args_list[2].args[0], expected_watch)
        sleep.assert_called_once_with(3)

        poll_responses = [
            gh(stdout="202\n"),
            gh(1, stderr="HTTP 404: Not Found"),
            gh(stdout=json.dumps({"status": "completed", "conclusion": "success"})),
        ]
        with (
            patch.object(pocket.sys.stdout, "isatty", return_value=False),
            patch.object(pocket.subprocess, "run", side_effect=poll_responses) as run,
            patch.object(pocket.time, "sleep") as sleep,
        ):
            run_id = pocket.dispatch("owner/repo", "recovery-test.yml", ref="main", action="backup")
        self.assertEqual(run_id, "202")
        self.assertEqual(run.call_count, 3)
        expected_view = ["gh", "run", "view", "202", "--repo", "owner/repo", "--json", "status,conclusion"]
        self.assertEqual(run.call_args_list[1].args[0], expected_view)
        self.assertEqual(run.call_args_list[2].args[0], expected_view)
        sleep.assert_called_once_with(3)

    def test_unconfirmed_pause_never_starts_backup(self):
        cases = (
            ("missing run id", True, [gh(stdout="null")]),
            ("tty watch failed", True, [gh(stdout="101\n"), gh(1)]),
            ("non-tty poll failed", False, [gh(stdout="101\n"), gh(stdout=json.dumps({"status": "completed", "conclusion": "cancelled"}))]),
        )
        for label, is_tty, responses in cases:
            with (
                self.subTest(case=label),
                patch.object(pocket.sys.stdout, "isatty", return_value=is_tty),
                patch.object(pocket.subprocess, "run", side_effect=responses),
                self.assertRaises(pocket.MaintenanceError),
                pocket.maintenance("repo", "one"),
            ):
                self.fail("unexpected backup")

    def test_resume_uses_existing_maintenance_run(self):
        with patch.object(pocket, "dispatch") as dispatch:
            with pocket.maintenance("repo", "one", "123") as owner:
                self.assertEqual(owner, "123")
                dispatch.assert_not_called()
            dispatch.assert_called_once_with("repo", "deploy.yml", maintenance_run="123")

    def test_recovery_test_dispatches_recovery_test_workflow_and_annotation(self):
        self.assertEqual(pocket.approval_annotation("recovery-test"), "infrastructure.kurza.click/enrolled-uid")
        pvc = {"metadata": {"uid": "abc", "annotations": {"infrastructure.kurza.click/enrolled-uid": "abc"}},
               "status": {"phase": "Bound"}}
        self.assertTrue(pocket.approved(pvc, annotation=pocket.approval_annotation("recovery-test")))
        self.assertFalse(pocket.approved(pvc))
        with patch.object(pocket, "dispatch", return_value="202") as dispatch:
            with pocket.maintenance("repo", "abc", profile="recovery-test", ref="feat/x") as owner:
                self.assertEqual(owner, "202")
            self.assertEqual([c.args + (c.kwargs,) for c in dispatch.call_args_list], [
                ("repo", "recovery-test.yml", {"ref": "feat/x", "action": "enroll-pause", "claim_uid": "abc", "maintenance_run": ""}),
                ("repo", "recovery-test.yml", {"ref": "feat/x", "action": "deploy", "maintenance_run": "202"}),
            ])


if __name__ == "__main__":
    unittest.main()
