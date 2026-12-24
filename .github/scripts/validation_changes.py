"""Select checks for the changes a PR adds to its immediate base."""
import os
import subprocess

ALL = {"foundation", "cluster", "bootstrap", "identity", "manifests", "render"}


def checks_for(path):
    if path.startswith("docs/") or path in {"README.md", "AGENTS.md", "GLOSSARY.md", "CODING_STANDARDS.md"}:
        return set()
    if path.startswith("terraform/layers/00-foundation/"):
        return {"foundation"}
    if path.startswith(("terraform/layers/01-cluster/", "images/")):
        return {"cluster"}
    if path.startswith("terraform/layers/03-identity/"):
        return {"identity"}
    if path.startswith("environments/"):
        return {"cluster", "bootstrap", "identity", "manifests", "render"}

    # Rendering uses mocked bootstrap state and both environment profiles.
    if path.startswith("terraform/layers/02-bootstrap/") or path in {
        "argocd/values/argocd.yaml", "argocd/charts/pocket-id/pocket-host.txt",
    }:
        return {"bootstrap", "manifests", "render"}
    if path.startswith("argocd/") or path in {
        "tests/check_manifests.py", ".github/scripts/pocket_waf.py", "scripts/pocket.py",
    }:
        return {"manifests", "render"}

    if path in {
        ".github/workflows/validate.yml",
        ".github/workflows/_stack-ci-gate.yml",
        ".github/scripts/validation_changes.py",
    }:
        return ALL
    if path.startswith(".github/actions/terraform/"):
        return ALL
    if path in {"pyproject.toml", ".github/actionlint.yaml"}:
        return {"manifests"}
    if path.startswith(("tests/", "scripts/", ".github/scripts/", ".github/workflows/", ".github/actions/")):
        return {"manifests"}  # Python, shell, and workflow lint/tests only
    return ALL


def select(base, head):
    try:
        # A depth-two checkout contains GitHub's test merge and both parents.
        parents = subprocess.check_output(["git", "rev-parse", "HEAD^1", "HEAD^2"], text=True).split()
        if parents != [base, head]:
            print("::warning::Unexpected PR merge parents. Running all checks.")
            return ALL
        # Treat moves as deletion + addition so both paths select checks.
        diff = subprocess.check_output(["git", "diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD", "--"])
    except (OSError, subprocess.CalledProcessError):
        print("::warning::Could not compare the PR with its base. Running all checks.")
        return ALL

    checks = set()
    for path in diff.split(b"\0"):
        if path:
            checks.update(checks_for(os.fsdecode(path)))
    return checks


if __name__ == "__main__":
    selected = select(os.environ.get("BASE_SHA"), os.environ.get("HEAD_SHA"))
    print("Selected checks:", ", ".join(sorted(selected)) or "none")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for check in sorted(ALL):
            print(f"{check}={str(check in selected).lower()}", file=output)
