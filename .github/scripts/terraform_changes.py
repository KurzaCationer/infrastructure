"""Select Terraform checks and ordered applies for the checked-out event."""

import json
import os
import subprocess

LAYERS = ("cluster", "bootstrap", "identity")


def changed_paths():
    # PR checkout is the synthetic merge commit. Compare it to its base.
    base = os.environ.get("BASE_SHA")
    if os.environ["GITHUB_EVENT_NAME"] not in ("push", "pull_request") or not base:
        return None
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"],
        stdout=subprocess.PIPE,
    )
    if diff.returncode:
        print("Base unavailable, running all layers.")
        return None
    return os.fsdecode(diff.stdout).split("\0")


def select(paths):
    if paths is None:
        return set(LAYERS), LAYERS[0], True

    validate = set()
    changed = set()
    manifests = False
    for path in paths:
        if path.startswith(("argocd/", "terraform/bootstrap/charts/")):
            manifests = True
        if path in (".github/scripts/check_manifests.py", ".github/workflows/pocket-id-enrollment.yml",
                    "scripts/backup-pocket-id.py", "scripts/restore-pocket-id.py",
                    "scripts/tests/test_pocket_id_backup.py"):
            manifests = True
        elif path.startswith((".github/scripts/", ".github/workflows/terraform")):
            return set(LAYERS), LAYERS[0], True
        elif path.startswith("terraform/") and not path.endswith("/README.md"):
            if path.startswith("terraform/cluster/hcloud-init/"):
                continue  # Built separately by Hetzner Cloud Initialization.
            layer = path.split("/")[1]
            if layer not in LAYERS:
                return set(LAYERS), LAYERS[0], True
            validate.add(layer)
            if not path.startswith(f"terraform/{layer}/tests/"):
                changed.add(layer)

    # Later layers consume remote state from earlier ones.
    for index, layer in enumerate(LAYERS):
        if layer in changed:
            validate.update(LAYERS[index:])
            return validate, layer, manifests
    return validate, "", manifests


if __name__ == "__main__":
    validate, start_layer, manifests = select(changed_paths())
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("validate=" + json.dumps(sorted(validate)), file=output)
        print("start_layer=" + start_layer, file=output)
        print("manifests=" + json.dumps(manifests), file=output)
