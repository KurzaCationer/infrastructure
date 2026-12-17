"""Select PR checks and decide whether an event needs full reconciliation."""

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


def select(paths, event):
    validate, relevant, manifests = classify(paths)
    if event == "pull_request":
        return validate, False, manifests
    return set(LAYERS) if relevant else set(), relevant, False


def classify(paths):
    if paths is None:
        return set(LAYERS), True, True

    validate = set()
    deploy = False
    manifests = False
    for path in paths:
        if path.endswith(".md"):
            continue
        if (path.startswith(("argocd/", "terraform/bootstrap/charts/", "terraform/bootstrap/values/"))
                or path in ("terraform/bootstrap/main.tf", "terraform/bootstrap/outputs.tf",
                            "terraform/bootstrap/.terraform.lock.hcl",
                            "terraform/bootstrap/tests/credentials.tftest.hcl")):
            manifests = True
        if (path.startswith(".github/scripts/test_") or path in (
                "renovate.json",
                ".github/scripts/check_manifests.py", ".github/workflows/pocket-id-enrollment.yml",
                "scripts/backup-pocket-id.py", "scripts/restore-pocket-id.py",
                "scripts/tests/test_pocket_id_backup.py")):
            manifests = True
        elif path.startswith((".github/scripts/", ".github/actions/validate-terraform/",
                              ".github/workflows/terraform")):
            return set(LAYERS), True, True
        elif path.startswith("terraform/"):
            if path.startswith("terraform/cluster/hcloud-init/"):
                continue  # Built separately by Hetzner Cloud Initialization.
            layer = path.split("/")[1]
            if layer not in LAYERS:
                return set(LAYERS), True, True
            validate.add(layer)
            if not path.startswith(f"terraform/{layer}/tests/"):
                # Downstream PR checks consume remote state from earlier layers.
                validate.update(LAYERS[LAYERS.index(layer):])
                deploy = True
    return validate, deploy, manifests


if __name__ == "__main__":
    validate, deploy, manifests = select(changed_paths(), os.environ["GITHUB_EVENT_NAME"])
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("validate=" + json.dumps(sorted(validate)), file=output)
        print("deploy=" + json.dumps(deploy), file=output)
        print("manifests=" + json.dumps(manifests), file=output)
