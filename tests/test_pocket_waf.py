import os
import unittest
from typing import Any
from unittest.mock import patch

import pocket_waf as waf


class EnrollmentWorkflow(unittest.TestCase):
    def setUp(self):
        self.ip = "1.1.1.1"
        self.enterContext(patch.dict(os.environ, POCKET_OPERATOR_IP=self.ip,
                                     CLAIM_UID="one", GITHUB_RUN_ATTEMPT="1"))
        self.claim: dict[str, Any] = {
            "metadata": {"uid": "one", "resourceVersion": "23"},
            "status": {"phase": "Bound"},
        }
        self.rule = {**waf.rule(self.ip, True), "id": "managed"}
        self.rules = {"id": "zone", "rules": [self.rule, {"ref": "unrelated"}]}
        self.zone = {"name": "kurza.nl", "status": "active", "id": "a" * 32}
        self.api = self.enterContext(patch.object(waf, "api"))
        self.get = self.enterContext(patch.object(waf, "get_claim", return_value=self.claim))
        self.record = self.enterContext(patch.object(waf, "record"))
        self.run_mock = self.enterContext(patch.object(waf.subprocess, "run"))

    def test_pause_validates_pvc_without_cloudflare(self):
        waf.run("pause")
        self.claim["status"]["phase"] = "Pending"
        with self.assertRaises(RuntimeError):
            waf.run("pause")
        self.api.assert_not_called()

    def test_install_requires_health_before_deferring_identity(self):
        with patch.object(waf, "probe") as probe, patch.dict(os.environ, MODE="bootstrap"):
            self.claim["status"]["phase"] = "Pending"
            with self.assertRaises(RuntimeError):
                waf.verify()
            probe.assert_not_called()
            self.claim["status"]["phase"] = "Bound"
            self.assertFalse(waf.verify())
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(
                [call.args for call in probe.call_args_list],
                [("signup/setup", "403"), (".well-known/openid-configuration", "403")],
            )
            calls = [call.args[0] for call in self.run_mock.call_args_list]
            self.assertTrue(any("healthcheck" in cmd for cmd in calls))
            self.assertTrue(any("rollout" in cmd for cmd in calls))

    def test_release_cannot_defer_missing_approval(self):
        for mode in ("release", "reconcile-identity"):
            with self.subTest(mode=mode), patch.dict(os.environ, MODE=mode), self.assertRaisesRegex(SystemExit, "approval"):
                waf.verify()

    def test_restrict_verifies_denial_even_if_service_is_down(self):
        with patch.dict(os.environ, MODE="restrict"), patch.object(waf, "probe") as probe:
            self.assertFalse(waf.verify())
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(
                [call.args for call in probe.call_args_list],
                [("signup/setup", "403"), (".well-known/openid-configuration", "403")],
            )
            self.assertFalse(any("healthcheck" in c.args[0] for c in self.run_mock.call_args_list))

    def test_new_zone(self):
        self.get.return_value = None
        self.api.side_effect = [None, {}, self.rules]
        waf.run("bootstrap")
        method, path, body = self.api.call_args_list[1].args
        self.assertEqual((method, path), ("POST", "/rulesets"))
        self.assertEqual(body["rules"], [waf.rule(self.ip, True)])

    def test_existing_rules_preserved(self):
        self.api.side_effect = [{"id": "zone", "rules": [{"ref": "other"}]},
                                {}, self.rules]
        waf.run("restrict")
        method, path, body = self.api.call_args_list[1].args
        self.assertEqual((method, path), ("POST", "/rulesets/zone/rules"))
        self.assertEqual(body["position"], {"before": ""})
        self.record.assert_called_once_with(self.claim, False)

    def test_interrupted_setup(self):
        self.api.side_effect = [self.rules, self.rules]
        waf.run("bootstrap")
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ["GET", "GET"])
        self.record.assert_not_called()

    def test_move_existing_rule_first(self):
        reordered = {"id": "zone", "rules": self.rules["rules"][::-1]}
        self.api.side_effect = [reordered, {}, self.rules]
        waf.run("bootstrap")
        self.assertEqual(self.api.call_args_list[1].args[2]["position"], {"before": ""})

    def test_unverified_rule_stops_bootstrap(self):
        self.get.return_value = None
        self.api.side_effect = [None, {}, {"rules": [{"ref": "other"}]}]
        with self.assertRaises(RuntimeError):
            waf.run("bootstrap")

    def test_migration(self):
        self.api.side_effect = [None, None]
        with self.assertRaises(RuntimeError):
            waf.run("bootstrap")
        waf.run("adopt")
        self.record.assert_called_once_with(self.claim, True)
        self.claim["metadata"]["annotations"] = {waf.APPROVAL: "one"}
        waf.run("bootstrap")
        self.assertEqual(self.api.call_count, 2)

    def test_reject_mismatched_restore_target_before_changing_waf(self):
        with patch.dict(os.environ, CLAIM_UID="other"), self.assertRaises(RuntimeError):
            waf.run("restrict")
        self.api.assert_not_called()
        self.record.assert_not_called()

    def test_reject_stale_claim_or_rerun(self):
        for key in ("CLAIM_UID", "GITHUB_RUN_ATTEMPT"):
            with patch.dict(os.environ, {key: ""}):
                self.api.side_effect = [self.rules]
                with self.assertRaises((ValueError, RuntimeError)):
                    waf.run("release")
        self.record.assert_not_called()

    def test_release(self):
        disabled = {"rules": [{**self.rule, "enabled": False}]}
        self.api.side_effect = [self.rules, {}, disabled]
        waf.run("release")
        method, path, body = self.api.call_args_list[1].args
        self.assertEqual((method, path), ("PATCH", "/rulesets/zone/rules/managed"))
        self.assertFalse(body["enabled"])
        self.assertNotIn("position", body)
        self.record.assert_called_once_with(self.claim, True)

    def test_replacement_claim_reactivates_rule(self):
        disabled = {"id": "zone", "rules": [{**self.rule, "enabled": False}]}
        self.claim["metadata"]["annotations"] = {waf.APPROVAL: "previous"}
        self.api.side_effect = [disabled, {}, self.rules]
        waf.run("bootstrap")
        self.assertTrue(self.api.call_args_list[1].args[2]["enabled"])

    def test_discover_parent_zone(self):
        waf.zone_id.cache_clear()
        with patch.object(waf, "cloudflare", side_effect=[[], [self.zone]]) as lookup:
            self.assertEqual(waf.zone_id(waf.hostname()), self.zone["id"])
            self.assertEqual([call.args[1] for call in lookup.call_args_list],
                             ["?name=auth.kurza.nl", "?name=kurza.nl"])

    def test_delegated_zone(self):
        waf.zone_id.cache_clear()
        zone = {**self.zone, "name": "auth.kurza.nl"}
        with patch.object(waf, "cloudflare", return_value=[zone]) as lookup:
            self.assertEqual(waf.zone_id(waf.hostname()), zone["id"])
            lookup.assert_called_once_with("GET", "?name=auth.kurza.nl")

    def test_reject_unavailable_or_ambiguous_zone(self):
        for result in ([], [self.zone, self.zone], [{**self.zone, "status": "pending"}],
                       [{**self.zone, "name": "example.org"}]):
            waf.zone_id.cache_clear()
            with patch.object(waf, "cloudflare", return_value=result):
                with self.assertRaises((ValueError, RuntimeError)):
                    waf.zone_id("kurza.nl")

    def test_claim_changes_during_release(self):
        self.api.side_effect = [self.rules]
        self.get.side_effect = [self.claim, None]
        with self.assertRaises(RuntimeError):
            waf.run("release")
        self.record.assert_not_called()
        self.assertEqual(self.api.call_count, 1)

    def test_restore_rule_on_conflict(self):
        disabled = {"id": "zone", "rules": [{**self.rule, "enabled": False}]}
        self.api.side_effect = [self.rules, {}, disabled, disabled, {}, self.rules]
        self.record.side_effect = RuntimeError("claim changed")
        with self.assertRaisesRegex(RuntimeError, "claim changed"):
            waf.run("release")
        self.assertTrue(self.api.call_args_list[-2].args[2]["enabled"])

    def test_dual_stack_operator(self):
        ipv6 = "2606:4700:4700::1111"
        addresses = "\ufeff 2606:4700:4700:0:0:0:0:1111 \r\n\r\n1.1.1.1\r\n" + ipv6
        expected = self.rule["expression"][:-1] + f" and ip.src ne {ipv6})"
        self.assertEqual(waf.rule(addresses, True)["expression"], expected)
        self.assertEqual(waf.rule(f"{self.ip}\n{ipv6}", False)["expression"], expected)
        self.assertEqual(waf.rule(f"{self.ip}\n{self.ip}\n", True)["expression"],
                         self.rule["expression"])

    def test_ipv6_slash_64_cidr_operator(self):
        # Host bits are normalized to the /64 network address and deduplicated.
        addresses = (
            "1.1.1.1\n"
            "2606:4700:4700:0:ec83:4fe5:e189:bd19/64\n"
            "2606:4700:4700::/64\n"
        )
        expected = self.rule["expression"][:-1] + " and not ip.src in {2606:4700:4700::/64})"
        self.assertEqual(waf.rule(addresses, True)["expression"], expected)

        cidr_only = "2606:4700:4700::/64\n2606:4700:4701::1/64"
        self.assertEqual(
            waf.rule(cidr_only, True)["expression"],
            '(lower(http.host) in {"auth.kurza.nl" "auth.kurza.nl."} '
            "and not ip.src in {2606:4700:4700::/64 2606:4700:4701::/64})",
        )

    def test_mixed_operator_sources(self):
        sources = (
            "10.0.0.1\n192.0.2.9/24\n192.0.2.0/24\n2001:db8::1/56\n"
            "192.0.2.1..192.0.2.9\nfd00::1..fd00::f"
        )
        self.assertIn(
            "ip.src ne 10.0.0.1 and not ip.src in {192.0.2.0/24 "
            "192.0.2.1..192.0.2.9 2001:db8::/56 fd00::1..fd00::f}",
            waf.rule(sources, True)["expression"],
        )

    def test_prefix_boundaries(self):
        for cidr in ("0.0.0.0/0", "::/0", "1.1.1.1/32", "fe80::1/128"):
            with self.subTest(cidr=cidr):
                self.assertIn(f"not ip.src in {{{cidr}}}", waf.rule(cidr, True)["expression"])

    def test_invalid_line_prevents_update(self):
        for addresses in (" \r\n", "1.1.1.1\ninvalid", "1.1.1.1\nfe80::1%eth0",
                          "1.1.1.1\n::/129", "1.1.1.1\n192.0.2.1..invalid"):
            with patch.dict(os.environ, POCKET_OPERATOR_IP=addresses), self.assertRaises(ValueError):
                waf.configure(self.rules, True)
        self.api.assert_not_called()

    def test_invalid_operator(self):
        for address in (
            "",
            "1.1.1.1/33",
            "1.1.1.1 or true",
            "192.0.2.9..192.0.2.1",
            "192.0.2.1..::1",
            "192.0.2.1..192.0.2.2} or true",
            "2606:4700:4700::%eth0/64",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                waf.rule(address, True)

    def test_env_overrides_apply_to_managed_record_and_verify(self):
        env = {
            "POCKET_HOST": "auth.kurza.click",
            "WAF_RULE_REF": "kurza_test_pocket_id_enrollment",
            "WAF_RULE_DESCRIPTION": "Pocket ID recovery test enrollment",
            "ENROLLMENT_ANNOTATION": "infrastructure.kurza.click/enrolled-uid",
            "MODE": "release",
        }
        with patch.dict(os.environ, env, clear=False):
            prod_rule = {"ref": waf.REF, "id": "prod"}
            test_rule = {**waf.rule(self.ip, True), "id": "test"}
            self.assertEqual(waf.managed({"rules": [prod_rule, test_rule]}), test_rule)
            self.assertIsNone(waf.managed({"rules": [prod_rule]}))

            self.claim["metadata"]["annotations"] = {waf.APPROVAL: "one"}
            with self.assertRaisesRegex(SystemExit, "approval"):
                waf.verify()

            self.claim["metadata"]["annotations"] = {"infrastructure.kurza.click/enrolled-uid": "one"}
            with patch.object(waf, "probe") as probe:
                self.assertTrue(waf.verify())
                probe.assert_called_once_with(".well-known/openid-configuration", "200")


class EnrollmentRecordOverrideTests(unittest.TestCase):
    def test_record_uses_enrollment_annotation_override(self):
        claim = {"metadata": {"uid": "one", "resourceVersion": "23"}}
        with (
            patch.dict(os.environ, {"ENROLLMENT_ANNOTATION": "infrastructure.kurza.click/enrolled-uid"}, clear=False),
            patch.object(waf.subprocess, "run") as run,
        ):
            waf.record(claim, True)
            patch_arg = run.call_args.args[0][-1]
            self.assertIn('"infrastructure.kurza.click/enrolled-uid": "one"', patch_arg)
            self.assertNotIn(waf.APPROVAL, patch_arg)
