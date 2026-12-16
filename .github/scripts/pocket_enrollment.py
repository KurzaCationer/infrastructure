"""Check the operator's enrollment approval for this specific Pocket ID PVC."""

import json
import sys

APPROVAL = "infrastructure.kurza.nl/enrolled-uid"


def approved(claim):
    metadata = claim["metadata"]
    uid = metadata["uid"]
    return (
        bool(uid)
        and not metadata.get("deletionTimestamp")
        and claim.get("status", {}).get("phase") == "Bound"
        and metadata.get("annotations", {}).get(APPROVAL) == uid
    )


if __name__ == "__main__":
    print(json.dumps(approved(json.load(sys.stdin))))
