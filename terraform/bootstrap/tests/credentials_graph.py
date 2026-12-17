"""Verify first-boot ordering without connecting to S3 or Kubernetes."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def bootstrap_graph():
    root = Path(__file__).resolve().parents[1]
    # Unlike terraform test, graph needs an initialized backend. Use only the
    # configuration and pinned providers from the backend-free validation run.
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        for source in [*root.glob("*.tf"), root / ".terraform.lock.hcl"]:
            shutil.copyfile(source, work / source.name)
        (work / "backend_override.tf").write_text('terraform {\n  backend "local" {}\n}\n')
        env = dict(os.environ, TF_DATA_DIR=str(work / ".terraform"))
        subprocess.run(
            ["terraform", "init", "-input=false", "-lockfile=readonly",
             f"-plugin-dir={root / '.terraform' / 'providers'}"],
            cwd=work, env=env, check=True, stdout=subprocess.DEVNULL,
        )
        return subprocess.check_output(["terraform", "graph"], cwd=work, env=env, text=True)


if __name__ == "__main__":
    graph = bootstrap_graph()
    auth = "kubernetes_secret_v1.public_bitwarden_auth"
    for dependent, prerequisite in [
        (auth, "kubernetes_namespace_v1.external_dns"),
        (auth, "kubernetes_namespace_v1.external_dns_melanie"),
        ("helm_release.argocd", auth),
    ]:
        if f'"{dependent}" -> "{prerequisite}"' not in graph:
            raise SystemExit(f"{dependent} must wait for {prerequisite}")
