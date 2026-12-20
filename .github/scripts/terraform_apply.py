"""Check teardown readiness and run private Terraform plans and applies."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

PLAN = "deployment.tfplan"
LAYER_DIRS = {
    "cluster": "01-cluster",
    "bootstrap": "02-bootstrap",
    "identity": "03-identity",
}
OPTIONS = ("-input=false", "-no-color", "-lock-timeout=5m")


def current_layer():
    return re.sub(r"^\d+-", "", Path.cwd().name)
ACTIONS = (["no-op"], ["read"], ["create"], ["update"], ["delete"],
           ["delete", "create"], ["create", "delete"])


def protected(resource):
    kind, name = resource["type"], resource["name"]
    if kind == "hcloud_server":
        return True
    return (kind, name) in {
        ("kubernetes_namespace_v1", "pocket_id"),
        ("aws_ssm_parameter", "pocket_id_encryption"),
        ("aws_ssm_parameter", "pocket_id_api"),
        ("pocketid_group", "argocd_admins"),
        ("pocketid_client", "argocd"),
        ("aws_ssm_parameter", "argocd_client"),
    }


def inspect_plan(plan, *, established=False):
    if (not isinstance(plan, dict) or not isinstance(plan.get("format_version"), str)
            or not re.fullmatch(r"1\.\d+", plan["format_version"])
            or plan.get("errored") is not False or plan.get("complete") is not True
            or not isinstance(plan.get("resource_changes"), list)):
        raise ValueError
    drift = plan.get("resource_drift", [])
    if not isinstance(drift, list):
        raise ValueError
    for resource in drift:
        if not isinstance(resource, dict) or resource["change"]["actions"] not in ACTIONS:
            raise ValueError
        if "delete" in resource["change"]["actions"] and protected(resource):
            sys.exit(f"Protected {resource['type']} disappeared. Recover or import it before continuing.")
    counts = {"create": 0, "update": 0, "delete": 0}
    for resource in plan["resource_changes"]:
        if not isinstance(resource, dict) or resource.get("mode") not in ("managed", "data"):
            raise ValueError
        if not all(isinstance(resource.get(key), str) and resource[key].strip()
                   for key in ("address", "type", "name")):
            raise ValueError
        actions = resource["change"]["actions"]
        if actions not in ACTIONS:
            raise ValueError
        for action in counts:
            counts[action] += int(action in actions)
        if established and "create" in actions and protected(resource):
            sys.exit(f"Unexpected creation of protected {resource['type']}. Check state and recovery.")
        if "delete" in actions and protected(resource):
            # Only print a known type. Addresses may include private instance keys.
            sys.exit(f"Deletion or replacement of protected {resource['type']} blocked. "
                     "See the maintenance procedure in docs/operations.md.")

    print("Plan changes:", counts)


def is_capacity_error(raw):
    """Return True only for unmistakable Hetzner capacity or placement exhaustion errors."""
    if not raw:
        return False
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    patterns = (
        r"resource_unavailable",
        r"error during placement",
        r"server type .* is unavailable",
        r"no capacity.*(?:nbg1|fsn1|hel1|location)",
        r"location .* temporarily unavailable",
    )
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def print_error_diagnostics(raw):
    if not raw:
        return
    secrets = [os.environ[k] for k in ("TF_VAR_tailscale_auth_key",
                                      "TF_VAR_eso_aws_access_key_id", "TF_VAR_eso_aws_secret_access_key",
                                      "CF_WAF_TOKEN", "POCKET_OPERATOR_IP", "HCLOUD_TOKEN") if os.environ.get(k)]
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "diagnostic":
            continue
        diag = event.get("diagnostic")
        if not isinstance(diag, dict) or diag.get("severity") != "error":
            continue
        summary = str(diag.get("summary") or "Unknown error").strip()
        address = str(diag.get("address") or "").strip()
        for secret in secrets:
            summary = summary.replace(secret, "[redacted]")
            address = address.replace(secret, "[redacted]")
        prefix = f"[{address}] " if address else ""
        print(f"Error: {prefix}{summary}", file=sys.stderr, flush=True)


def terraform(command, *args):
    # Even CLI diagnostics can contain credentials. Never forward raw provider
    # stderr or diagnostic details; print only redacted error summaries.
    extra = ["-json"] if command == "apply" else []
    try:
        return subprocess.run(
            ["terraform", command, *extra, *args], check=True, stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if command in ("show", "state", "apply") else subprocess.DEVNULL,
        ).stdout
    except subprocess.CalledProcessError as error:
        if command == "apply":
            print_error_diagnostics(error.stdout)
        if Path("errored.tfstate").exists():
            sys.exit("Emergency Terraform state exists on the runner. Stop retries and recover state "
                     "privately. Never upload plaintext state to Actions artifacts.")
        sys.exit(f"Terraform {command} failed in {Path.cwd().name}. Inspect privately before retrying.")
    except OSError:
        if Path("errored.tfstate").exists():
            sys.exit("Emergency Terraform state exists on the runner. Stop retries and recover state "
                     "privately. Never upload plaintext state to Actions artifacts.")
        sys.exit(f"Terraform {command} failed in {Path.cwd().name}. Inspect privately before retrying.")


def managed_resources():
    # A successful pull prints nothing for an absent state. Data sources can
    # survive the last managed instance and need no provider access to remove.
    raw = terraform("state", "pull")
    if raw == b"":
        return set()
    try:
        state = json.loads(raw)
        if state["version"] != 4 or not isinstance(state["resources"], list):
            raise ValueError
        managed = set()
        for resource in state["resources"]:
            if resource["mode"] not in ("managed", "data") or not isinstance(resource["instances"], list):
                raise ValueError
            if resource["mode"] == "managed" and resource["instances"]:
                managed.add((resource["type"], resource["name"]))
        return managed
    except (ValueError, KeyError, TypeError, RecursionError):
        sys.exit("Cannot inspect Terraform state. Operation blocked.")


def has_managed_resources():
    return bool(managed_resources())


def check_state():
    layer = current_layer()
    managed = managed_resources()
    status = os.environ["STATUS"]
    if status == "disabled" or os.getenv("REBUILD") == "true":
        if managed:
            sys.exit(f"Fresh installation requires empty {layer} state")
    elif status == "enabled":
        if layer == "cluster" and not any(kind == "hcloud_server" for kind, _ in managed):
            sys.exit("Missing cluster server. Recover the cluster state before deploying.")
        if layer == "bootstrap" and not {
            ("kubernetes_namespace_v1", "pocket_id"),
            ("aws_ssm_parameter", "pocket_id_encryption"),
            ("aws_ssm_parameter", "pocket_id_api"),
        } <= managed:
            sys.exit("Missing protected bootstrap state. Recover the originals before deploying.")


def run(operation):
    print(f"Terraform {operation} in {Path.cwd().name}", flush=True)
    if operation == "check-state":
        check_state()
        return
    if operation in ("preflight", "destroy"):
        if not has_managed_resources():
            print("Layer already empty")
            return
        if current_layer() == "cluster":
            os.environ["TF_VAR_tailscale_auth_key"] = "unused-for-destroy"
    if os.path.exists(PLAN):
        sys.exit("A saved deployment plan already exists. Review it before continuing.")
    try:
        _execute(operation)
        if operation == "destroy" and has_managed_resources():
            sys.exit("Managed resources remain after teardown")
    finally:
        if operation in ("apply", "destroy") and os.path.isfile(PLAN):
            os.unlink(PLAN)


def apply_cluster_with_fallback(locations):
    """Try ordered Hetzner locations on capacity-only failures while cluster state stays empty."""
    if current_layer() != "cluster":
        sys.exit("Location fallback is supported only for the cluster layer.")
    if os.getenv("TF_VAR_profile") != "test-ephemeral":
        sys.exit("Location fallback is restricted to test-ephemeral runs.")
    for index, loc in enumerate(locations):
        os.environ["TF_VAR_location"] = loc
        print(f"Attempting cluster apply in location '{loc}' ({index + 1}/{len(locations)})", flush=True)
        if os.path.exists(PLAN):
            sys.exit("A saved deployment plan already exists. Review it before continuing.")
        os.umask(0o077)
        try:
            terraform("plan", *OPTIONS, f"-out={PLAN}")
            try:
                inspect_plan(json.loads(terraform("show", "-json", PLAN)),
                             established=os.getenv("STATUS") == "enabled")
            except (ValueError, KeyError, TypeError, RecursionError):
                sys.exit("Cannot inspect the saved Terraform plan. Apply blocked.")
            result = subprocess.run(
                ["terraform", "apply", "-json", *OPTIONS, PLAN],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            )
            if result.returncode == 0:
                if os.environ.get("GITHUB_OUTPUT"):
                    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
                        print(f"location={loc}", file=out)
                if os.environ.get("GITHUB_STEP_SUMMARY"):
                    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                        summary.write(f"- **Hetzner location**: `{loc}`\n")
                return loc
            print_error_diagnostics(result.stdout)
            if Path("errored.tfstate").exists():
                sys.exit("Emergency Terraform state exists on the runner. Stop retries and recover state "
                         "privately. Never upload plaintext state to Actions artifacts.")
            can_retry = (
                index + 1 < len(locations)
                and is_capacity_error(result.stdout)
                and not has_managed_resources()
            )
            if not can_retry:
                sys.exit(f"Terraform apply failed in cluster (location={loc}). Inspect privately before retrying.")
            print(f"Capacity failure in '{loc}' with empty cluster state; trying '{locations[index + 1]}'.", flush=True)
        finally:
            if os.path.isfile(PLAN):
                os.unlink(PLAN)
    sys.exit("All Hetzner locations failed due to capacity limits.")


def _execute(operation):
    os.umask(0o077)
    if operation == "preflight":
        terraform("plan", "-destroy", "-refresh=true", *OPTIONS)
        return
    if operation not in ("apply", "destroy"):
        sys.exit("Unsupported Terraform operation.")
    mode = ["-destroy"] if operation == "destroy" else []
    terraform("plan", *mode, *OPTIONS, f"-out={PLAN}")
    if operation == "apply":
        try:
            inspect_plan(json.loads(terraform("show", "-json", PLAN)),
                         established=os.getenv("STATUS") == "enabled")
        except (ValueError, KeyError, TypeError, RecursionError):
            sys.exit("Cannot inspect the saved Terraform plan. Apply blocked.")
    terraform("apply", *OPTIONS, PLAN)


if __name__ == "__main__":
    operation, layer = sys.argv[1], sys.argv[2]
    if layer not in LAYER_DIRS:
        sys.exit("Unknown layer")
    if operation in ("apply", "apply-fallback", "check-state"):
        if os.getenv("TF_VAR_profile") == "test-ephemeral":
            import environment_profile
            environment_profile.require_ci_apply_authorization("test-ephemeral", os.getenv("REHEARSAL_ENV", ""))
        # Only installation and explicit enrollment/reconciliation may create protected identity objects.
        if layer == "identity" and operation == "apply" and os.getenv("MODE") in {"release", "adopt", "reconcile-identity"}:
            os.environ["STATUS"] = "enrollment"
        elif os.getenv("STATUS") not in {"disabled", "installing", "enabled"}:
            sys.exit("Missing deployment context. Apply blocked.")
    os.chdir(Path(__file__).resolve().parents[2] / "terraform" / "layers" / LAYER_DIRS[layer])
    if operation == "apply-fallback":
        locs = [loc.strip() for loc in os.getenv("LOCATION_CANDIDATES", "nbg1,fsn1,hel1").split(",") if loc.strip()]
        if not locs or any(loc not in {"nbg1", "fsn1", "hel1"} for loc in locs):
            sys.exit("Invalid LOCATION_CANDIDATES.")
        apply_cluster_with_fallback(locs)
    else:
        run(operation)
