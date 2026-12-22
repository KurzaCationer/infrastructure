"""Fetch the admin configuration or check cluster health on Windows and Linux."""
import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from pocket import default_kubeconfig, load_local_profile, tf_data_dir

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = Path.home() / ".kube" / "kurza-infrastructure.yaml"


def setting(name, profile="production"):
    value = os.getenv(name)
    if value and value.strip():
        return value.strip()
    data = load_local_profile(profile)
    mapping = {
        "TF_STATE_BUCKET": data["tfStateBucket"],
        "AWS_REGION": data["awsRegion"],
    }
    if name in mapping and mapping[name]:
        return str(mapping[name])
    raise ValueError(f"Missing {name}")


def private_file(path):
    if os.name == "nt":
        row, = csv.reader(subprocess.check_output(
            ["whoami", "/user", "/fo", "csv", "/nh"], text=True).splitlines())
        sid = row[1]
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
                       check=True, stdout=subprocess.DEVNULL)
        # Reject any unexpected access rule before writing credentials.
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "$ErrorActionPreference='Stop'; $a=Get-Acl -LiteralPath $env:CONFIG_PATH;"
                        "$r=$a.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]);"
                        "if (!$a.AreAccessRulesProtected -or $r.Count -ne 1 -or "
                        "$r[0].IdentityReference.Value -ne $env:CONFIG_OWNER) {exit 1}"],
                       env=dict(os.environ, CONFIG_PATH=str(path), CONFIG_OWNER=sid), check=True)
    else:
        path.chmod(0o600)


def fetch(path, profile="production"):
    tf = ["terraform", f"-chdir={ROOT / 'terraform/layers/01-cluster'}"]
    data_dir = tf_data_dir(profile, "cluster")
    tf_env = None
    if data_dir is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
        tf_env = {**os.environ, "TF_DATA_DIR": str(data_dir)}
    subprocess.run([*tf, "init", "-reconfigure", "-input=false", "-lockfile=readonly",
                    f"-backend-config=bucket={setting('TF_STATE_BUCKET', profile)}",
                    f"-backend-config=region={setting('AWS_REGION', profile)}"],
                   check=True, env=tf_env)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        private_file(temp)
        with temp.open("wb") as target:
            subprocess.run([*tf, "output", "-raw", "kubeconfig"], stdout=target, check=True, env=tf_env)
        if not temp.stat().st_size:
            raise ValueError("Empty kubeconfig")
        config = json.loads(subprocess.check_output(
            ["kubectl", f"--kubeconfig={temp}", "config", "view", "--minify", "-o", "json"]))
        server = config["clusters"][0]["cluster"]["server"]
        if not server.startswith("https://") or not server.endswith(".ts.net:6443"):
            raise ValueError("Expected the private MagicDNS Kubernetes endpoint")
        temp.replace(path)
        print(f"Saved {path} for {server}")
    finally:
        temp.unlink(missing_ok=True)


def check(path, profile="production"):
    timeout = "--timeout=" + os.getenv("ROLLOUT_TIMEOUT", "180s")
    data = load_local_profile(profile)
    namespaces = ["external-secrets", "tailscale", "argocd", "cert-manager",
                  *data["accounts"].keys(), "pocket-id"]
    if data.get("probeHost"):
        namespaces.append("rehearsal-probe")

    def kube(*args):
        subprocess.run(["kubectl", f"--kubeconfig={path}", "--request-timeout=30s", *args], check=True)

    kube("get", "nodes", "-o", "wide")
    kube("wait", "nodes", "--all", "--for=condition=Ready", timeout)
    kube("-n", "traefik", "rollout", "status", "daemonset/traefik", timeout)
    kube("wait", "gatewayclass/traefik", "--for=condition=Accepted", timeout)
    for namespace in namespaces:
        kube("-n", namespace, "wait", "deployment", "--all", "--for=condition=Available", timeout)
    kube("-n", "argocd", "rollout", "status", "statefulset/argocd-application-controller", timeout)
    kube("-n", "argocd", "get", "applications")
    for field, value in (("sync", "Synced"), ("health", "Healthy")):
        kube("-n", "argocd", "wait", "applications", "--all",
             f"--for=jsonpath={{.status.{field}.status}}={value}", timeout)
    kube("-n", "public-ingress", "wait", "certificates", "--all", "--for=condition=Ready", timeout)
    kube("-n", "public-ingress", "wait", "gateway/public", "--for=condition=Programmed", timeout)
    kube("get", "httproutes", "-A")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["fetch", "check"])
    parser.add_argument("--profile", choices=["production", "test-ephemeral"], default="production")
    parser.add_argument("--file", type=Path, default=None)
    args = parser.parse_args()
    default_path = Path(os.getenv("KUBECONFIG_PATH") or default_kubeconfig(args.profile))
    file = (args.file or default_path).expanduser().absolute()
    try:
        if args.command == "fetch" or not file.exists() or not file.stat().st_size:
            fetch(file, profile=args.profile)
        if args.command == "check":
            check(file, profile=args.profile)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
