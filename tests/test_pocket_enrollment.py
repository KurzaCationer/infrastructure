import unittest
from typing import Any

from pocket_waf import APPROVAL, approved


class EnrollmentTests(unittest.TestCase):
    def test_claim_lifecycle(self):
        metadata: dict[str, Any] = {"uid": "first"}
        claim = {"metadata": metadata, "status": {"phase": "Bound"}}
        self.assertFalse(approved(claim))
        metadata["annotations"] = {APPROVAL: "first"}
        self.assertTrue(approved(claim))
        metadata["deletionTimestamp"] = "2026-12-16T00:00:00Z"
        self.assertFalse(approved(claim))
        del metadata["deletionTimestamp"]
        metadata["uid"] = "replacement"
        self.assertFalse(approved(claim))
        metadata["annotations"][APPROVAL] = "replacement"
        claim["status"]["phase"] = "Pending"
        self.assertFalse(approved(claim))
