"""Delete GitOps root Application and Tailscale ingress resources before destroying bootstrap."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT_APPLICATION = "infrastructure"
ARGOCD_NAMESPACE = "argocd"
INGRESS_NAME = "argocd"
PROXY_GROUP_NAME = "argocd-ingress"

REPO_ROOT = Path(__file__).resolve().parents[2]
CLUSTER_DIR = REPO_ROOT / "terraform" / "layers" / "01-cluster"
BOOTSTRAP_DIR = REPO_ROOT / "terraform" / "layers" / "02-bootstrap"

CLEANUP_TARGETS = (
    ("applications.argoproj.io", ["application.argoproj.io", ROOT_APPLICATION, f"--namespace={ARGOCD_NAMESPACE}", "--timeout=300s"]),
    (None, ["ingress", INGRESS_NAME, f"--namespace={ARGOCD_NAMESPACE}", "--timeout=120s"]),
    ("proxygroups.tailscale.com", ["proxygroup.tailscale.com", PROXY_GROUP_NAME, "--timeout=120s"]),
)


def bootstrap_has_resources():
    # Reuse terraform_apply's state inspection without duplicating state parsing logic.
    import terraform_apply

    previous = Path.cwd()
    try:
        os.chdir(BOOTSTRAP_DIR)
        return terraform_apply.has_managed_resources()
    finally:
        os.chdir(previous)


def fetch_kubeconfig(destination):
    result = subprocess.run(
        ["terraform", f"-chdir={CLUSTER_DIR}", "output", "-raw", "kubeconfig"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        sys.exit("Unable to read cluster kubeconfig output before bootstrap cleanup.")
    destination.write_bytes(result.stdout)


def crd_exists(kubeconfig, crd_name):
    result = subprocess.run(
        ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
         "get", "crd", crd_name, "--ignore-not-found=true", "-o", "name"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"Failed checking CRD {crd_name}: {result.stderr.strip()}")
    return bool(result.stdout.strip())


def cleanup_targets():
    ingress_name = os.environ.get("TS_INGRESS_NAME", INGRESS_NAME)
    proxy_group_name = os.environ.get("TS_PROXY_GROUP_NAME", PROXY_GROUP_NAME)
    return (
        ("applications.argoproj.io", ["application.argoproj.io", ROOT_APPLICATION, f"--namespace={ARGOCD_NAMESPACE}", "--timeout=300s"]),
        (None, ["ingress", ingress_name, f"--namespace={ARGOCD_NAMESPACE}", "--timeout=120s"]),
        ("proxygroups.tailscale.com", ["proxygroup.tailscale.com", proxy_group_name, "--timeout=120s"]),
    )


def delete_resources(kubeconfig):
    for crd_name, args in cleanup_targets():
        if crd_name and not crd_exists(kubeconfig, crd_name):
            print(f"CRD {crd_name} absent; skipping {args[0]}/{args[1]}.", flush=True)
            continue
        print(f"Deleting {args[0]}/{args[1]}...", flush=True)
        subprocess.run(
            ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
             "delete", *args, "--ignore-not-found=true", "--wait=true"],
            check=True,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, help="Optional local kubeconfig path (defaults to cluster state output).")
    args = parser.parse_args(argv)

    if args.kubeconfig is None and not bootstrap_has_resources():
        print("Bootstrap layer already empty; skipping cleanup.")
        return 0

    if args.kubeconfig is not None:
        kubeconfig = args.kubeconfig.expanduser().resolve()
        if not kubeconfig.is_file() or not kubeconfig.stat().st_size:
            sys.exit(f"Kubeconfig does not exist or is empty: {kubeconfig}")
        delete_resources(kubeconfig)
        return 0

    if hasattr(os, "umask"):
        os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="bootstrap-cleanup-") as work:
        kubeconfig = Path(work) / "kubeconfig"
        fetch_kubeconfig(kubeconfig)
        delete_resources(kubeconfig)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
