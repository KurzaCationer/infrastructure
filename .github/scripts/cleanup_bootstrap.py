"""Delete GitOps root Application, Tailscale ingress, and ESO blockers before destroying bootstrap."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT_APPLICATION = "infrastructure"
ARGOCD_NAMESPACE = "argocd"
INGRESS_NAME = "argocd"
PROXY_GROUP_NAME = "argocd-ingress"

# External Secrets Operator omits Argo CD's cascade finalizer so ESO stays alive
# during root deletion. Delete ExternalSecrets before 02-bootstrap tears down
# namespaces concurrently, and remove ESO's cluster-scoped fail-closed webhooks
# so terminating namespaces cannot deadlock if external-secrets disappears first.
ESO_NAMESPACE = "external-secrets"
ESO_DEPLOYMENTS = ("external-secrets", "external-secrets-webhook")
ESO_CRD = "externalsecrets.external-secrets.io"
ESO_FINALIZER = "externalsecrets.external-secrets.io/externalsecret-cleanup"
ESO_VALIDATING_WEBHOOKS = (
    "externalsecret-validate",
    "secretstore-validate",
)

# Argo CD Applications in argocd/root/templates/*.yaml that intentionally omit
# resources-finalizer.argocd.argoproj.io because ordered teardown is handled by
# this script and 02-bootstrap rather than Argo CD cascade deletion.
NON_FINALIZED_APPLICATIONS = frozenset({
    "argocd",
    "external-secrets",
    "external-secrets-store",
    "pocket-id",
    "tailscale-operator",
})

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
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"Failed checking CRD {crd_name}: {result.stderr.strip()}")
    return bool(result.stdout.strip())


def eso_available(kubeconfig):
    for deployment in ESO_DEPLOYMENTS:
        result = subprocess.run(
            ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
             "get", "deployment", deployment, f"--namespace={ESO_NAMESPACE}",
             "--ignore-not-found=true", "-o", "jsonpath={.status.availableReplicas}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            sys.exit(f"Failed checking ESO deployment {deployment}: {result.stderr.strip()}")
        raw = result.stdout.strip()
        if not raw.isdigit() or int(raw) < 1:
            return False
    return True


def delete_eso_webhooks(kubeconfig):
    for webhook in ESO_VALIDATING_WEBHOOKS:
        print(f"Deleting validatingwebhookconfiguration/{webhook}...", flush=True)
        subprocess.run(
            ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
             "delete", "validatingwebhookconfiguration", webhook, "--timeout=60s",
             "--ignore-not-found=true", "--wait=true"],
            check=True,
        )


def clear_orphaned_eso_finalizers(kubeconfig):
    result = subprocess.run(
        ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
         "get", ESO_CRD, "--all-namespaces", "-o", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(f"Failed listing {ESO_CRD}: {result.stderr.strip()}")
    items = json.loads(result.stdout or "{}").get("items") or []
    for item in items:
        meta = item.get("metadata") or {}
        finalizers = meta.get("finalizers") or []
        if ESO_FINALIZER not in finalizers:
            continue
        namespace = meta["namespace"]
        name = meta["name"]
        remaining = [entry for entry in finalizers if entry != ESO_FINALIZER]
        print(f"Clearing orphaned ESO finalizer on {namespace}/{name}...", flush=True)
        subprocess.run(
            ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
             "patch", ESO_CRD, name, f"--namespace={namespace}",
             "--type=merge", "-p", json.dumps({"metadata": {"finalizers": remaining}})],
            check=True,
        )


def cleanup_external_secrets(kubeconfig):
    has_crd = crd_exists(kubeconfig, ESO_CRD)
    if has_crd and eso_available(kubeconfig):
        print(f"Deleting all {ESO_CRD} while ESO is running...", flush=True)
        subprocess.run(
            ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
             "delete", ESO_CRD, "--all", "--all-namespaces", "--timeout=120s",
             "--ignore-not-found=true", "--wait=true"],
            check=True,
        )
        delete_eso_webhooks(kubeconfig)
        return

    # ESO controller/webhook is unavailable (e.g., retrying after an interrupted destroy):
    # remove the fail-closed validating webhooks first so patching/deleting orphaned
    # ExternalSecrets does not fail against a missing webhook Service.
    delete_eso_webhooks(kubeconfig)
    if not has_crd:
        print(f"CRD {ESO_CRD} absent; skipping ExternalSecret cleanup.", flush=True)
        return
    clear_orphaned_eso_finalizers(kubeconfig)
    print(f"Deleting remaining {ESO_CRD}...", flush=True)
    subprocess.run(
        ["kubectl", f"--kubeconfig={kubeconfig}", "--request-timeout=30s",
         "delete", ESO_CRD, "--all", "--all-namespaces", "--timeout=60s",
         "--ignore-not-found=true", "--wait=true"],
        check=True,
    )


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
    cleanup_external_secrets(kubeconfig)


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
