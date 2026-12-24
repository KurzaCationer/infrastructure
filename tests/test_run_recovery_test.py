"""Offline unit tests for scripts/run-recovery-test.py."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hetzner_availability as ha

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run-recovery-test.py"
SPEC = importlib.util.spec_from_file_location("run_recovery_test", SCRIPT_PATH)
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MOD
SPEC.loader.exec_module(MOD)


class RunRecoveryTestHelpers(unittest.TestCase):
    def test_dry_run_exits_zero_without_touching_cloud_or_writing_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            backups_dir = Path(tmp) / "backups"
            with (
                patch.object(MOD, "run_cmd", side_effect=AssertionError("unexpected command")),
                patch.object(MOD, "http_json", side_effect=AssertionError("unexpected HTTP call")),
            ):
                rc = MOD.main([
                    "--dry-run",
                    "--runs-dir", str(runs_dir),
                    "--backups-dir", str(backups_dir),
                ])
            self.assertEqual(rc, 0)
            self.assertFalse(runs_dir.exists())

    def test_refuses_paths_inside_git_repo(self):
        with self.assertRaisesRegex(MOD.RehearsalError, "inside a Git repository"):
            MOD.ensure_outside_git(MOD.REPO_ROOT / "tmp-run", "--runs-dir")

    def test_read_ssm_refuses_production_prefix(self):
        with self.assertRaisesRegex(MOD.RehearsalError, "Refusing to read SSM parameter"):
            MOD.read_ssm_rehearsal_secret(
                "/kurza-infrastructure/provisioning/hcloud-token",
                "eu-central-1",
                "/kurza-recovery-test",
            )

    def test_choose_location_pins_only_single_available_or_explicit(self):
        self.assertEqual(MOD.choose_location_input(None, ("fsn1",)), "fsn1")
        self.assertEqual(MOD.choose_location_input(None, ("nbg1", "hel1")), "auto")
        self.assertEqual(MOD.choose_location_input(None, None), "auto")
        self.assertEqual(MOD.choose_location_input("nbg1", ("fsn1",)), "nbg1")

    def test_availability_check_prompts_on_error_and_stops_on_stockout(self):
        profile = {"allowedLocations": ["nbg1", "fsn1", "hel1"], "serverType": "cax21"}
        with patch.object(ha, "check_availability", side_effect=ha.AvailabilityError("down")):
            self.assertEqual(
                MOD.check_rehearsal_availability(profile, explicit_location=None, skip=False, prompt_fn=lambda _: "y"),
                "auto",
            )
            with self.assertRaisesRegex(MOD.RehearsalError, "Aborted"):
                MOD.check_rehearsal_availability(profile, explicit_location=None, skip=False, prompt_fn=lambda _: "n")

        empty_report = ha.AvailabilityReport("cax21", ("nbg1", "fsn1", "hel1"), (), ("nbg1", "fsn1", "hel1"), ("nbg1", "fsn1", "hel1"))
        with patch.object(ha, "check_availability", return_value=empty_report):
            with self.assertRaisesRegex(MOD.RehearsalError, "out of stock"):
                MOD.check_rehearsal_availability(profile, explicit_location=None, skip=False)

    def test_verify_rehearsal_clean_rejects_non_disabled_or_populated_state(self):
        profile = {"tfStateBucket": "test-state", "awsRegion": "eu-central-1"}
        with patch.object(MOD, "s3_read_text", return_value="enabled"):
            with self.assertRaisesRegex(MOD.RehearsalError, "expected 'disabled'"):
                MOD.verify_rehearsal_clean(profile)

        populated = json.dumps({"version": 4, "resources": [{"mode": "managed", "instances": [{}]}]})
        with patch.object(MOD, "s3_read_text", side_effect=["disabled", populated, None, None]):
            with self.assertRaisesRegex(MOD.RehearsalError, "not empty"):
                MOD.verify_rehearsal_clean(profile)

        empty = json.dumps({"version": 4, "resources": []})
        with patch.object(MOD, "s3_read_text", side_effect=["disabled", empty, None, empty]):
            MOD.verify_rehearsal_clean(profile)

    def test_extract_and_delete_verified_server(self):
        raw = json.dumps({
            "version": 4,
            "resources": [{
                "mode": "managed",
                "type": "hcloud_server",
                "instances": [{"attributes": {
                    "id": "42",
                    "name": "kurza-recovery-test",
                    "ipv4_address": "1.2.3.4",
                    "ipv6_address": "",
                    "location": "nbg1",
                }}],
            }],
            "outputs": {"kubeconfig": {"value": "apiVersion: v1"}},
        })
        info = MOD.extract_server_info(raw, "kurza-recovery-test")
        self.assertEqual(info["id"], 42)
        with self.assertRaisesRegex(MOD.RehearsalError, "does not match"):
            MOD.extract_server_info(raw, "other-cluster")

        with patch.object(MOD, "http_json", side_effect=[(200, {"server": {"id": 99, "name": "wrong"}})]):
            with self.assertRaisesRegex(MOD.RehearsalError, "mismatch"):
                MOD.delete_verified_server(info, "tok")

        calls = []

        def fake_http(method, url, **kwargs):
            calls.append((method, url))
            return (200, {"server": {"id": 42, "name": "kurza-recovery-test"}}) if method == "GET" else (200, {})

        with patch.object(MOD, "http_json", side_effect=fake_http):
            MOD.delete_verified_server(info, "tok")
        self.assertEqual(calls, [
            ("GET", "https://api.hetzner.cloud/v1/servers/42"),
            ("DELETE", "https://api.hetzner.cloud/v1/servers/42"),
        ])

    def test_delete_verified_cluster_sidecars_removes_named_resources_and_orphaned_csi_volumes(self):
        raw = json.dumps({
            "version": 4,
            "resources": [
                {"mode": "managed", "type": "hcloud_firewall", "instances": [{"attributes": {"id": "10", "name": "kurza-recovery-test"}}]},
                {"mode": "managed", "type": "hcloud_network", "instances": [{"attributes": {"id": "20", "name": "kurza-recovery-test"}}]},
                {"mode": "managed", "type": "hcloud_placement_group", "instances": [{"attributes": {"id": "30", "name": "kurza-recovery-test-control-plane"}}]},
                {"mode": "managed", "type": "hcloud_ssh_key", "instances": [{"attributes": {"id": "40", "name": "kurza-recovery-test"}}]},
            ],
        })
        calls = []

        def fake_http(method, url, **kwargs):
            calls.append((method, url))
            if method == "GET" and url.endswith("/firewalls/10"):
                return (200, {"firewall": {"id": 10, "name": "kurza-recovery-test"}})
            if method == "GET" and url.endswith("/networks/20"):
                return (200, {"network": {"id": 20, "name": "kurza-recovery-test"}})
            if method == "GET" and url.endswith("/placement_groups/30"):
                return (404, {})
            if method == "GET" and url.endswith("/ssh_keys/40"):
                return (200, {"ssh_key": {"id": 40, "name": "kurza-recovery-test"}})
            if method == "GET" and url.endswith("/volumes"):
                return (200, {"volumes": [
                    {"id": 91, "name": "pvc-dead", "server": None, "labels": {"csi.hetzner.cloud/managed": "true"}},
                    {"id": 92, "name": "pvc-attached", "server": 555, "labels": {"csi.hetzner.cloud/managed": "true"}},
                    {"id": 93, "name": "unrelated-vol", "server": None, "labels": {}},
                ]})
            return (200, {})

        with patch.object(MOD, "http_json", side_effect=fake_http):
            deleted = MOD.delete_verified_cluster_sidecars(raw, "kurza-recovery-test", "tok")

        self.assertEqual(
            deleted,
            ["firewalls/kurza-recovery-test", "networks/kurza-recovery-test", "ssh_keys/kurza-recovery-test", "volumes/pvc-dead"],
        )
        self.assertIn(("DELETE", "https://api.hetzner.cloud/v1/volumes/91"), calls)
        self.assertNotIn(("DELETE", "https://api.hetzner.cloud/v1/volumes/92"), calls)
        self.assertNotIn(("DELETE", "https://api.hetzner.cloud/v1/volumes/93"), calls)

        bad_raw = json.dumps({
            "version": 4,
            "resources": [
                {"mode": "managed", "type": "hcloud_network", "instances": [{"attributes": {"id": "20", "name": "kurza-infrastructure"}}]},
            ],
        })
        with self.assertRaisesRegex(MOD.RehearsalError, "does not match"):
            MOD.delete_verified_cluster_sidecars(bad_raw, "kurza-recovery-test", "tok")

    def test_prod_diff_and_report_format(self):
        base = {
            "states": {"cluster/terraform.tfstate": {"etag": "a", "version_id": "1"}},
            "pocket_http_status": 200,
            "dns": {"kurza.nl": ["1.1.1.1"]},
        }
        same = json.loads(json.dumps(base))
        self.assertEqual(MOD.diff_production_snapshots(base, same), [])
        changed = json.loads(json.dumps(base))
        changed["dns"]["kurza.nl"] = ["2.2.2.2"]
        self.assertEqual(len(MOD.diff_production_snapshots(base, changed)), 1)

        with tempfile.TemporaryDirectory() as tmp:
            args = MOD.parse_args(["--dry-run", "--runs-dir", str(Path(tmp) / "runs"), "--backups-dir", str(Path(tmp) / "b")])
            runner = MOD.RehearsalRunner(args)
            runner.state = {
                "run_id": "r1",
                "ref": "main",
                "head_sha": "abcdef1234567890",
                "initial_location": "nbg1",
                "recovery_location": "fsn1",
                "t0_utc": "2026-12-23T02:00:00Z",
                "t1_utc": "2026-12-23T02:15:30Z",
                "operator_wait_recovery_s": 90.0,
                "pre_loss_backup": {"sha256": "aaa"},
                "post_recovery_backup": {"sha256": "bbb"},
                "prod_diff": {"unchanged": True},
                "leftover_audit": {"hetzner": {"servers": [], "volumes": []}},
            }
            report = runner.build_report()
            self.assertIn("Total T0→T1**: `15m 30s`", report)
            self.assertIn("Automated recovery time**: `14m 0s`", report)
            self.assertIn("Operator wait time (during T0→T1)**: `1m 30s`", report)
            self.assertIn("Snippet for `docs/platform.md`", report)

    def test_failure_leaves_checkpoint_resumable_and_never_destroys(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            backups_dir = Path(tmp) / "backups"
            age_key = Path(tmp) / "recovery-test.agekey"
            age_key.write_text("AGE-SECRET-KEY-TEST", encoding="utf-8")
            args = MOD.parse_args([
                "--runs-dir", str(runs_dir),
                "--backups-dir", str(backups_dir),
                "--age-key", str(age_key),
                "--yes",
            ])
            runner = MOD.RehearsalRunner(args)

            def fake_phase(phase):
                if phase == "initial_deploy":
                    raise MOD.RehearsalError("simulated failure")
                runner.state["completed_phases"].append(phase)
                runner._save()

            with (
                patch.object(runner, "_run_phase", side_effect=fake_phase),
                patch.object(runner, "_dispatch_rehearsal", side_effect=AssertionError("must not auto-destroy")),
            ):
                rc = runner.run()
            self.assertEqual(rc, 1)
            assert runner.paths is not None
            saved = json.loads(runner.paths.state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["completed_phases"], ["preflight", "prod_baseline"])
            self.assertIn("initial_deploy", saved["last_error"])

    def test_audit_leftovers_detects_resources_and_falls_back_on_tailscale_403(self):
        profile = {
            "awsRegion": "eu-central-1",
            "parameterPrefix": "/kurza-recovery-test",
            "clusterName": "kurza-recovery-test",
            "pocketHost": "auth.kurza.click",
            "probeHost": "test.kurza.click",
            "wafRuleRef": "kurza_test_pocket_id_enrollment",
            "accounts": {
                "external-dns": {
                    "txtOwnerId": "kurza-recovery-test",
                    "zones": [{"name": "kurza.click"}],
                }
            },
            "tailscale": {
                "nodeTag": "tag:kurza-test-cluster",
                "operatorTag": "tag:kurza-test-k8s-operator",
                "proxyTag": "tag:kurza-test-k8s-proxy",
                "ingressTag": "tag:kurza-test-argocd",
                "serviceName": "svc:argocd-rebuild",
            },
        }

        def fake_http(method, url, **kwargs):
            if url.endswith("/servers"):
                return (200, {"servers": []})
            if url.endswith("/volumes"):
                return (200, {"volumes": [{"name": "leftover-vol"}]})
            if "/zones?name=kurza.click" in url:
                return (200, {"result": [{"id": "z1"}]})
            if "/dns_records" in url:
                return (200, {"result": [{"type": "TXT", "name": "a-auth.kurza.click", "content": "kurza-recovery-test"}]})
            if "http_request_firewall_custom" in url:
                return (200, {"result": {"rules": [{"ref": "kurza_test_pocket_id_enrollment"}]}})
            if url.endswith("/oauth/token"):
                return (200, {"access_token": "ts-tok"})
            if "/devices" in url or "/services" in url:
                return (403, {})
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            patch.object(MOD, "read_ssm_rehearsal_secret", return_value="secret"),
            patch.object(MOD, "http_json", side_effect=fake_http),
        ):
            audit = MOD.audit_leftovers(profile, prompt_fn=lambda _: "y")

        self.assertEqual(audit["hetzner"], {"servers": [], "volumes": ["leftover-vol"]})
        self.assertEqual(audit["cloudflare"], {"dns_records": ["TXT a-auth.kurza.click"], "waf_rule_present": True})
        self.assertEqual(audit["tailscale"], {"checked": "manual", "confirmed_clean": True})

    def test_verify_leap_micro_snapshot_passes_and_fails_with_hint(self):
        profile = {
            "awsRegion": "eu-central-1",
            "parameterPrefix": "/kurza-recovery-test",
            "serverType": "cax21",
        }
        good_payload = {
            "images": [
                {
                    "id": 100,
                    "status": "available",
                    "architecture": "x86",
                    "description": "OpenSUSE Leap Micro x86",
                    "labels": {"leapmicro-snapshot": "yes", "kube-hetzner/os": "leapmicro", "kube-hetzner/arch": "x86"},
                },
                {
                    "id": 473146785,
                    "status": "available",
                    "architecture": "arm",
                    "description": "OpenSUSE Leap Micro ARM K3S by Kube-Hetzner",
                    "created": "2026-12-23T00:00:00Z",
                    "labels": {"leapmicro-snapshot": "yes", "kube-hetzner/os": "leapmicro", "kube-hetzner/arch": "arm"},
                },
            ]
        }
        with (
            patch.object(MOD, "read_ssm_rehearsal_secret", return_value="hc-tok"),
            patch.object(MOD, "http_json", return_value=(200, good_payload)) as http_mock,
        ):
            found = MOD.verify_leap_micro_snapshot(profile)
        self.assertEqual(found["id"], 473146785)
        self.assertEqual(found["architecture"], "arm")
        self.assertIn("/images?type=snapshot", http_mock.call_args.args[1])

        bad_payloads = (
            {"images": []},
            {"images": [{"id": 100, "status": "available", "architecture": "x86", "labels": {"leapmicro-snapshot": "yes"}}]},
            {"images": [{"id": 101, "status": "creating", "architecture": "arm", "labels": {"leapmicro-snapshot": "yes"}}]},
        )
        for payload in bad_payloads:
            with (
                patch.object(MOD, "read_ssm_rehearsal_secret", return_value="hc-tok"),
                patch.object(MOD, "http_json", return_value=(200, payload)),
                self.assertRaisesRegex(MOD.RehearsalError, "images/build.sh arm"),
            ):
                MOD.verify_leap_micro_snapshot(profile)

    def test_pause_exit_saves_checkpoint_exits_42_and_resumes_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            backups_dir = Path(tmp) / "backups"
            age_key = Path(tmp) / "recovery-test.agekey"
            age_key.write_text("AGE-SECRET-KEY-TEST", encoding="utf-8")

            args = MOD.parse_args([
                "--runs-dir", str(runs_dir),
                "--backups-dir", str(backups_dir),
                "--age-key", str(age_key),
                "--yes",
                "--pause-exit",
            ])
            runner = MOD.RehearsalRunner(args, prompt_fn=lambda _: self.fail("unexpected input() in --pause-exit mode"))
            runner._init_or_load_state()
            assert runner.paths is not None
            runner.state["ref"] = "main"
            runner.state["head_sha"] = "a" * 40
            runner.state["completed_phases"] = ["preflight", "prod_baseline", "initial_deploy"]
            runner._save()
            run_id = runner.state["run_id"]

            # Stop 1: initial_enrollment Pause 1 exits 42 without invoking release-only.
            resume_args = MOD.parse_args([
                "--runs-dir", str(runs_dir),
                "--backups-dir", str(backups_dir),
                "--resume", run_id,
                "--pause-exit",
            ])
            r1 = MOD.RehearsalRunner(resume_args, prompt_fn=lambda _: self.fail("unexpected input()"))
            with patch.object(MOD, "run_cmd", side_effect=AssertionError("release must wait until after pause 1")):
                rc1 = r1.run()
            self.assertEqual(rc1, 42)
            state1 = json.loads(runner.paths.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state1["pending_pause"]["id"], "initial_enrollment:setup")
            self.assertNotIn("last_error", state1)
            self.assertNotIn("initial_enrollment", state1["completed_phases"])

            # Stop 2: resuming runs release-only once, then pauses at Pause 2 with exit 42.
            r2 = MOD.RehearsalRunner(resume_args, prompt_fn=lambda _: self.fail("unexpected input()"))
            with patch.object(MOD, "run_cmd") as release_cmd:
                rc2 = r2.run()
            self.assertEqual(rc2, 42)
            release_cmd.assert_called_once()
            self.assertIn("--release-only", release_cmd.call_args.args[0])
            state2 = json.loads(runner.paths.state_file.read_text(encoding="utf-8"))
            self.assertEqual(state2["pending_pause"]["id"], "initial_enrollment:verify_sso")
            self.assertIn("initial_enrollment:release", state2["completed_substeps"])

            # Stop 3: resuming after Pause 2 finishes initial_enrollment without re-running release-only.
            r3 = MOD.RehearsalRunner(resume_args, prompt_fn=lambda _: self.fail("unexpected input()"))
            with (
                patch.object(MOD, "run_cmd", side_effect=AssertionError("must not re-run release-only")),
                patch.object(r3, "_capture_and_verify_backup", side_effect=MOD.RehearsalError("stop at next phase")),
            ):
                rc3 = r3.run()
            self.assertEqual(rc3, 1)
            state3 = json.loads(runner.paths.state_file.read_text(encoding="utf-8"))
            self.assertIn("initial_enrollment", state3["completed_phases"])
            self.assertIsNone(state3["pending_pause"])

    def test_cleanup_leftovers_guard_rejects_non_rehearsal_identifiers(self):
        base = {
            "profile": "recovery-test",
            "awsRegion": "eu-central-1",
            "parameterPrefix": "/kurza-recovery-test",
            "pocketHost": "auth.kurza.click",
            "probeHost": "test.kurza.click",
            "wafRuleRef": "kurza_test_pocket_id_enrollment",
            "accounts": {"external-dns": {"txtOwnerId": "kurza-recovery-test", "zones": [{"name": "kurza.click"}]}},
            "tailscale": {
                "nodeTag": "tag:kurza-test-cluster",
                "operatorTag": "tag:kurza-test-k8s-operator",
                "proxyTag": "tag:kurza-test-k8s-proxy",
                "ingressTag": "tag:kurza-test-argocd",
                "serviceName": "svc:argocd-rebuild",
            },
        }
        MOD.verify_rehearsal_cleanup_scope(base)

        mutations = (
            ("prefix", {"parameterPrefix": "/kurza-infrastructure"}),
            ("zone", {"accounts": {"external-dns": {"txtOwnerId": "x", "zones": [{"name": "kurza.nl"}]}}}),
            ("tag", {"tailscale": {**base["tailscale"], "nodeTag": "tag:kurza-cluster"}}),
            ("service", {"tailscale": {**base["tailscale"], "serviceName": "svc:argocd"}}),
        )
        for label, override in mutations:
            bad = {**base, **override}
            with (
                self.subTest(case=label),
                patch.object(MOD, "http_json", side_effect=AssertionError("must fail closed before any API call")),
                self.assertRaises(MOD.RehearsalError),
            ):
                MOD.cleanup_leftovers(bad)

    def test_cleanup_leftovers_deletes_only_rehearsal_resources_and_reaudits(self):
        profile = {
            "profile": "recovery-test",
            "awsRegion": "eu-central-1",
            "parameterPrefix": "/kurza-recovery-test",
            "clusterName": "kurza-recovery-test",
            "pocketHost": "auth.kurza.click",
            "probeHost": "test.kurza.click",
            "wafRuleRef": "kurza_test_pocket_id_enrollment",
            "accounts": {"external-dns": {"txtOwnerId": "kurza-recovery-test", "zones": [{"name": "kurza.click"}]}},
            "tailscale": {
                "nodeTag": "tag:kurza-test-cluster",
                "operatorTag": "tag:kurza-test-k8s-operator",
                "proxyTag": "tag:kurza-test-k8s-proxy",
                "ingressTag": "tag:kurza-test-argocd",
                "serviceName": "svc:argocd-rebuild",
            },
        }
        deletes: list[str] = []

        def fake_http(method, url, **kwargs):
            if method == "DELETE":
                deletes.append(url)
                return (200, {})
            if "/zones?name=kurza.click" in url:
                return (200, {"result": [{"id": "z1", "name": "kurza.click"}]})
            if "/dns_records" in url:
                return (200, {"result": [
                    {"id": "r1", "type": "A", "name": "auth.kurza.click", "content": "1.2.3.4"},
                    {"id": "r2", "type": "TXT", "name": "a-auth.kurza.click", "content": "heritage=external-dns,external-dns/owner=kurza-recovery-test"},
                    {"id": "r3", "type": "A", "name": "unrelated.kurza.click", "content": "5.6.7.8"},
                ]})
            if "http_request_firewall_custom" in url:
                return (200, {"result": {"id": "rs1", "rules": [
                    {"id": "rule-disabled", "ref": "kurza_test_pocket_id_enrollment", "enabled": False},
                    {"id": "rule-other", "ref": "unrelated_rule", "enabled": False},
                ]}})
            if url.endswith("/oauth/token"):
                return (200, {"access_token": "ts-tok"})
            if "/tailnet/-/devices" in url:
                return (200, {"devices": [
                    {"id": "dev-offline", "hostname": "kurza-recovery-test", "tags": ["tag:kurza-test-cluster"], "connectedToControl": False},
                    {"id": "dev-online", "hostname": "kurza-recovery-test-live", "tags": ["tag:kurza-test-cluster"], "connectedToControl": True},
                    {"id": "dev-prod", "hostname": "kurza-prod", "tags": ["tag:kurza-cluster"], "connectedToControl": False},
                ]})
            if url.endswith("/tailnet/-/services"):
                return (200, {"vipServices": [
                    {"name": "svc:argocd-rebuild"},
                    {"name": "svc:argocd"},
                ]})
            raise AssertionError(f"Unexpected call: {method} {url}")

        clean_audit = {
            "hetzner": {"servers": [], "volumes": []},
            "cloudflare": {"dns_records": [], "waf_rule_present": False},
            "tailscale": {"checked": "auto", "devices": [], "services": []},
        }
        with (
            patch.object(MOD, "read_ssm_rehearsal_secret", return_value="secret"),
            patch.object(MOD, "http_json", side_effect=fake_http),
            patch.object(MOD, "audit_leftovers", return_value=clean_audit) as reaudit,
        ):
            outcome = MOD.cleanup_leftovers(profile, non_interactive=True)

        reaudit.assert_called_once()
        self.assertEqual(outcome["audit"], clean_audit)
        self.assertEqual(outcome["deleted"]["dns_records"], ["A auth.kurza.click", "TXT a-auth.kurza.click"])
        self.assertTrue(outcome["deleted"]["waf_rule_deleted"])
        self.assertEqual(outcome["deleted"]["tailscale_devices"], ["kurza-recovery-test"])
        self.assertEqual(outcome["deleted"]["skipped_online_devices"], ["kurza-recovery-test-live"])
        self.assertEqual(outcome["deleted"]["tailscale_services"], ["svc:argocd-rebuild"])
        self.assertIn("https://api.cloudflare.com/client/v4/zones/z1/dns_records/r1", deletes)
        self.assertIn("https://api.cloudflare.com/client/v4/zones/z1/dns_records/r2", deletes)
        self.assertNotIn("https://api.cloudflare.com/client/v4/zones/z1/dns_records/r3", deletes)
        self.assertIn("https://api.cloudflare.com/client/v4/zones/z1/rulesets/rs1/rules/rule-disabled", deletes)
        self.assertIn("https://api.tailscale.com/api/v2/device/dev-offline", deletes)
        self.assertNotIn("https://api.tailscale.com/api/v2/device/dev-online", deletes)
        self.assertNotIn("https://api.tailscale.com/api/v2/device/dev-prod", deletes)
        self.assertIn("https://api.tailscale.com/api/v2/tailnet/-/services/svc:argocd-rebuild", deletes)

    def test_destroy_and_audit_does_not_auto_cleanup_unless_opted_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = MOD.parse_args(["--runs-dir", str(Path(tmp) / "runs"), "--backups-dir", str(Path(tmp) / "b")])
            runner = MOD.RehearsalRunner(args)
            runner._init_or_load_state()
            with (
                patch.object(runner, "_dispatch_rehearsal", return_value="999"),
                patch.object(MOD, "audit_leftovers", return_value={"ok": True}),
                patch.object(MOD, "cleanup_leftovers", side_effect=AssertionError("must not auto-run")),
            ):
                runner._run_phase("destroy_and_audit")

            opt_args = MOD.parse_args([
                "--runs-dir", str(Path(tmp) / "runs"),
                "--backups-dir", str(Path(tmp) / "b"),
                "--cleanup-leftovers",
            ])
            opt_runner = MOD.RehearsalRunner(opt_args)
            opt_runner._init_or_load_state()
            with (
                patch.object(opt_runner, "_dispatch_rehearsal", return_value="999"),
                patch.object(MOD, "audit_leftovers", return_value={"before": True}),
                patch.object(MOD, "cleanup_leftovers", return_value={"deleted": {"waf_rule_deleted": True}, "audit": {"after": True}}) as cleanup,
            ):
                opt_runner._run_phase("destroy_and_audit")
            cleanup.assert_called_once()
            self.assertEqual(opt_runner.state["leftover_audit"], {"after": True})


if __name__ == "__main__":
    unittest.main()
