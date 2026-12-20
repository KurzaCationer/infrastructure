"""Unit tests for environment profile loading, pairing, and isolation guards."""
from __future__ import annotations

import copy
import unittest

import environment_profile as ep


class EnvironmentProfileTests(unittest.TestCase):
    def test_checked_in_profiles_load_and_test_ephemeral_is_isolated(self):
        prod = ep.load_profile("production")
        test = ep.load_profile("test-ephemeral")
        self.assertEqual(prod["environment"], "production")
        self.assertEqual(test["environment"], "recovery-test")
        self.assertTrue(test["singleZone"])
        self.assertEqual(test["includeApps"], [])
        self.assertEqual(test["pocketHost"], "auth.kurza.click")
        self.assertEqual(test["probeHost"], "test.kurza.click")
        self.assertIsNone(test["targetRevision"])
        self.assertEqual(test["tailscale"]["serviceName"], "svc:argocd-rebuild")
        ep.validate_test_ephemeral_safety(test, production=prod)

    def test_pair_allowlist_rejects_mismatches_and_unknown_profiles(self):
        ep.validate_pair("production", "production")
        ep.validate_pair("test-ephemeral", "recovery-test")
        for profile, env_name in (
            ("production", "recovery-test"),
            ("test-ephemeral", "production"),
            ("test-ephemeral", "staging"),
            ("unknown", "production"),
        ):
            with self.subTest(profile=profile, env_name=env_name):
                with self.assertRaises(ep.ProfileError):
                    ep.validate_pair(profile, env_name)

    def test_single_zone_invariants_reject_extra_zones_apps_or_missing_probe(self):
        base = ep.load_profile("test-ephemeral")

        with_app = copy.deepcopy(base)
        with_app["includeApps"] = ["showcase-portfolio"]
        with self.assertRaisesRegex(ep.ProfileError, "includeApps"):
            ep.validate_profile_schema(with_app, expected_profile="test-ephemeral")

        without_probe = copy.deepcopy(base)
        without_probe["probeHost"] = None
        with self.assertRaisesRegex(ep.ProfileError, "probeHost"):
            ep.validate_profile_schema(without_probe, expected_profile="test-ephemeral")

        with_two_zones = copy.deepcopy(base)
        with_two_zones["accounts"]["external-dns"]["zones"].append({
            "name": "other.click",
            "apex": "other-root-https",
            "wildcard": "other-https",
        })
        with self.assertRaisesRegex(ep.ProfileError, "exactly 1 DNS account and 1 zone"):
            ep.validate_profile_schema(with_two_zones, expected_profile="test-ephemeral")

    def test_target_revision_rules_for_test_ephemeral(self):
        base = ep.load_profile("test-ephemeral")
        for bad_rev in ("main", "feature/foo", "abc123"):
            bad = copy.deepcopy(base)
            bad["targetRevision"] = bad_rev
            with self.subTest(bad_rev=bad_rev):
                with self.assertRaisesRegex(ep.ProfileError, "targetRevision"):
                    ep.validate_profile_schema(bad, expected_profile="test-ephemeral")

        pinned = copy.deepcopy(base)
        pinned["targetRevision"] = "a" * 40
        ep.validate_profile_schema(pinned, expected_profile="test-ephemeral")

    def test_anti_production_collision_guards(self):
        prod = ep.load_profile("production")
        base = ep.load_profile("test-ephemeral")

        def mutate(fn):
            cand = copy.deepcopy(base)
            fn(cand)
            return cand

        cases = [
            ("domain overlap", mutate(lambda c: c["accounts"]["external-dns"]["zones"].__setitem__(
                0, {"name": "sub.kurza.nl", "apex": "sub-root", "wildcard": "sub-wc"}
            ) or c.update(pocketHost="auth.sub.kurza.nl", probeHost="test.sub.kurza.nl")), "overlaps production zone"),
            ("cluster name", mutate(lambda c: c.update(clusterName=prod["clusterName"])), "clusterName"),
            ("state bucket", mutate(lambda c: c.update(tfStateBucket=prod["tfStateBucket"])), "tfStateBucket"),
            ("backup bucket", mutate(lambda c: c.update(backupBucket=prod["backupBucket"])), "backupBucket"),
            ("iam role", mutate(lambda c: c.update(awsIamRole=prod["awsIamRole"])), "awsIamRole"),
            ("age recipient", mutate(lambda c: c.update(pocketBackupAgeRecipient=prod["pocketBackupAgeRecipient"])), "pocketBackupAgeRecipient"),
            ("parameter prefix overlap", mutate(lambda c: (
                c.update(parameterPrefix="/kurza-infrastructure/test"),
                c["accounts"]["external-dns"].update(
                    parameterName="/kurza-infrastructure/test/networking/cf"
                ),
            )), "parameterPrefix"),
            ("txt owner", mutate(lambda c: c["accounts"]["external-dns"].update(txtOwnerId="kurza-infrastructure")), "txtOwnerId"),
            ("tailscale service", mutate(lambda c: c["tailscale"].update(serviceName="svc:argocd")), "tailscale.serviceName"),
            ("tailscale node tag", mutate(lambda c: c["tailscale"].update(nodeTag="tag:kurza-cluster")), "tailscale.nodeTag"),
            ("waf rule ref", mutate(lambda c: c.update(wafRuleRef=prod["wafRuleRef"])), "wafRuleRef"),
        ]
        for label, candidate, pattern in cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ep.ProfileError, pattern):
                    ep.validate_test_ephemeral_safety(candidate, production=prod)

    def test_env_var_collision_guards(self):
        prod = ep.load_profile("production")
        test = ep.load_profile("test-ephemeral")

        for env_vars, pattern in (
            ({"TF_STATE_BUCKET": "kurza-infrastructure-tf-state"}, "TF_STATE_BUCKET"),
            ({"BACKUP_BUCKET": "kurza-infrastructure-backups"}, "BACKUP_BUCKET"),
            ({"AWS_IAM_ROLE": "arn:aws:iam::154009488279:role/kurza-infrastructure-github-actions-role"}, "AWS_IAM_ROLE"),
            ({"TS_MAGICDNS_DOMAIN": "kurza.nl"}, "TS_MAGICDNS_DOMAIN"),
            ({"TF_STATE_BUCKET": "same-bucket", "BACKUP_BUCKET": "same-bucket"}, "distinct buckets"),
        ):
            with self.subTest(env_vars=env_vars):
                with self.assertRaisesRegex(ep.ProfileError, pattern):
                    ep.validate_test_ephemeral_safety(test, production=prod, env_vars=env_vars)

        ep.validate_test_ephemeral_safety(
            test,
            production=prod,
            env_vars={
                "TF_STATE_BUCKET": "kurza-recovery-test-tf-state",
                "BACKUP_BUCKET": "kurza-recovery-test-backups",
                "AWS_IAM_ROLE": "arn:aws:iam::154009488279:role/kurza-recovery-test-github-actions-role",
                "TS_MAGICDNS_DOMAIN": "example-tailnet.ts.net",
            },
        )

    def test_ci_apply_authorization_blocks_local_test_ephemeral(self):
        with self.assertRaisesRegex(ep.ProfileError, "restricted to GitHub Actions"):
            ep.require_ci_apply_authorization("test-ephemeral", "recovery-test", env={})
        with self.assertRaisesRegex(ep.ProfileError, "restricted to GitHub Actions"):
            ep.require_ci_apply_authorization("test-ephemeral", "recovery-test", env={"GITHUB_ACTIONS": "true"})
        with self.assertRaisesRegex(ep.ProfileError, "restricted to GitHub Actions"):
            ep.require_ci_apply_authorization("test-ephemeral", "recovery-test", env={"REHEARSAL_ENV": "recovery-test"})

        authorized = ep.require_ci_apply_authorization(
            "test-ephemeral",
            "recovery-test",
            env={
                "GITHUB_ACTIONS": "true",
                "REHEARSAL_ENV": "recovery-test",
                "TF_STATE_BUCKET": "kurza-recovery-test-tf-state",
                "BACKUP_BUCKET": "kurza-recovery-test-backups",
            },
        )
        self.assertEqual(authorized["profile"], "test-ephemeral")

    def test_cli_validate_and_authorize(self):
        self.assertEqual(ep.main(["validate", "--profile", "production", "--environment", "production"]), 0)
        self.assertEqual(ep.main(["validate", "--profile", "test-ephemeral", "--environment", "recovery-test"]), 0)
        self.assertEqual(ep.main(["validate", "--profile", "test-ephemeral", "--environment", "production"]), 1)
        self.assertEqual(ep.main(["authorize-apply", "--profile", "test-ephemeral", "--environment", "recovery-test"]), 1)


if __name__ == "__main__":
    unittest.main()
