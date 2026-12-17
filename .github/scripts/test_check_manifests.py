import copy
import json
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import check_manifests as checks


class SharedConfigurationTests(unittest.TestCase):
    def test_failed_bootstrap_reports_summary_without_state(self):
        events = [
            {"type": "test_state", "test_state": {"value": "private"}},
            {"type": "diagnostic", "diagnostic": {
                "severity": "error", "summary": "Provider checksum mismatch", "detail": "private",
            }},
        ]
        with patch.object(checks.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = "\n".join(map(json.dumps, events)).encode()
            with self.assertRaisesRegex(ValueError, "Provider checksum mismatch") as error:
                checks.bootstrap_state()
            self.assertNotIn("private", str(error.exception))

    def test_cleanup_image_drift_and_missing_renovate_match(self):
        values = checks.ARGO_VALUES.read_text(encoding="utf-8")
        objects = yaml.safe_load(values)["extraObjects"]
        renovate = json.loads(Path("renovate.json").read_text(encoding="utf-8"))
        checks.check_cleanup(objects, renovate, values)
        with self.assertRaisesRegex(ValueError, "discover"):
            checks.check_cleanup(objects, renovate, values.replace("image:", "other:", 1))
        job = checks.one(objects, "Job", "argocd-tailscale-cleanup")
        job["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.k8s.io/kubectl:v0.0.0"
        with self.assertRaisesRegex(ValueError, "matching"):
            checks.check_cleanup(objects, renovate, values)

    def test_hostname_drift(self):
        path = Path("argocd/workloads/pocket-id/resources.yaml")
        pocket = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        url = f"https://{checks.pocket_waf.hostname()}"
        checks.check_hostname(pocket, url)
        with self.assertRaisesRegex(ValueError, "bootstrap output"):
            checks.check_hostname(pocket, "https://wrong.invalid")
        layer = Path(".github/workflows/terraform-layer.yml")
        steps = yaml.safe_load(layer.read_text(encoding="utf-8"))["jobs"]["apply"]["steps"]
        probe, = [step["run"] for step in steps if step.get("id") == "pocket"]
        for path in ("$path", ".well-known/openid-configuration"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "probes"):
                checks.check_probes(probe.replace(f"{url}/{path}", f"https://wrong.invalid/{path}"), url)


@unittest.skipUnless(shutil.which("helm") and shutil.which("kubectl"), "Requires Helm and kubectl")
class BootstrapPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = checks.render_release({
            "name": "argocd-root", "namespace": "argocd", "chart": "charts/argocd-root",
            "values": [yaml.safe_dump({
                "organizationId": checks.ORGANIZATION, "publicIPv4": checks.PUBLIC_IP,
                "encryptionKeySecretId": checks.POCKET_KEYS["encryption-key"],
                "apiKeySecretId": checks.POCKET_KEYS["api-key"],
            })],
        })
        cls.source = checks.application_source(root, "infrastructure")
        cls.apps = checks.kustomize(cls.source)

    def test_swapped_pocket_ids(self):
        source = checks.application_source(self.apps, "pocket-id")
        pocket = checks.kustomize(source)
        expected = {"pocket-id": checks.POCKET_KEYS}
        checks.check_secrets(pocket, "pocket-id", expected)
        first, second = checks.one(pocket, "BitwardenSecret", "pocket-id")["spec"]["map"]
        first["bwSecretId"], second["bwSecretId"] = second["bwSecretId"], first["bwSecretId"]
        with self.assertRaisesRegex(ValueError, "mapping"):
            checks.check_secrets(pocket, "pocket-id", expected)

    def test_disabled_sync_and_broken_pointer(self):
        source = copy.deepcopy(self.source)
        patches = source["kustomize"]["patches"]
        pocket, = [p for p in patches if p["target"]["name"] == "pocket-id"]
        operations = yaml.safe_load(pocket["patch"])
        pocket["patch"] = yaml.safe_dump(operations[:-1])
        with self.assertRaisesRegex(ValueError, "Automated sync"):
            checks.application_source(checks.kustomize(source), "pocket-id")

        child = copy.deepcopy(checks.application_source(self.apps, "pocket-id"))
        secret, = child["kustomize"]["patches"]
        secret["patch"] = secret["patch"].replace("/map/0/", "/map/99/")
        with self.assertRaisesRegex(ValueError, "99"):
            checks.kustomize(child)

    def test_missing_target_and_wrong_cloudflare_mapping(self):
        source = checks.application_source(self.apps, "public-ingress")
        resources = checks.kustomize(source)
        checks.check_ingress(resources)
        gateway = checks.one(resources, "Gateway", "public")
        with patch.dict(gateway["metadata"]["annotations"], {checks.TARGET: "192.0.2.1"}):
            with self.assertRaisesRegex(ValueError, "Gateway"):
                checks.check_ingress(resources)
        secrets = {r["metadata"]["namespace"]: r["spec"] for r in resources
                   if r["kind"] == "BitwardenSecret"}
        primary_id = secrets["external-dns"]["map"][0]["bwSecretId"]
        secrets["external-dns-melanie"]["map"][0]["bwSecretId"] = primary_id
        with self.assertRaisesRegex(ValueError, "mapping"):
            checks.check_ingress(resources)

    def test_unmatched_patch_leaves_placeholder(self):
        source = copy.deepcopy(checks.application_source(self.apps, "public-ingress"))
        for item in source["kustomize"]["patches"]:
            if item["target"]["kind"] == "BitwardenSecret":
                item["target"]["name"] = "nonexistent"
        with self.assertRaisesRegex(ValueError, "placeholder"):
            checks.kustomize(source)
