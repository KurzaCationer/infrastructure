"""Unit tests for rehearsal location fallback classification and script overrides."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import cleanup_bootstrap
import pocket_waf
import terraform_apply


class RehearsalGuardTests(unittest.TestCase):
    def test_is_capacity_error_matches_only_capacity_exhaustion(self):
        self.assertTrue(terraform_apply.is_capacity_error("error: resource_unavailable in nbg1"))
        self.assertTrue(terraform_apply.is_capacity_error("Error during placement (cax21)"))
        self.assertTrue(terraform_apply.is_capacity_error("server type cax21 is unavailable"))
        self.assertTrue(terraform_apply.is_capacity_error("no capacity left in nbg1"))
        self.assertTrue(terraform_apply.is_capacity_error("location hel1 temporarily unavailable"))

        self.assertFalse(terraform_apply.is_capacity_error(""))
        self.assertFalse(terraform_apply.is_capacity_error("HTTP 401 unauthorized token"))
        self.assertFalse(terraform_apply.is_capacity_error("quota exceeded for servers"))
        self.assertFalse(terraform_apply.is_capacity_error("invalid firewall rule"))

    def test_pocket_waf_honors_env_overrides(self):
        with patch.dict(
            os.environ,
            {
                "POCKET_HOST": "auth.kurza.click",
                "WAF_RULE_REF": "kurza_test_pocket_id_enrollment",
                "WAF_RULE_DESCRIPTION": "Pocket ID recovery test enrollment",
            },
            clear=False,
        ):
            self.assertEqual(pocket_waf.hostname(), "auth.kurza.click")
            built = pocket_waf.rule("1.1.1.1", True)
            self.assertEqual(built["ref"], "kurza_test_pocket_id_enrollment")
            self.assertEqual(built["description"], "Pocket ID recovery test enrollment")
            self.assertIn("auth.kurza.click", built["expression"])

    def test_cleanup_bootstrap_honors_tailscale_env_overrides(self):
        with patch.dict(
            os.environ,
            {"TS_INGRESS_NAME": "argocd-rebuild", "TS_PROXY_GROUP_NAME": "argocd-rebuild-ingress"},
            clear=False,
        ):
            targets = cleanup_bootstrap.cleanup_targets()
            self.assertEqual(targets[1][1][1], "argocd-rebuild")
            self.assertEqual(targets[2][1][1], "argocd-rebuild-ingress")


if __name__ == "__main__":
    unittest.main()
