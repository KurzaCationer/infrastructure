"""Check teardown readiness and run private Terraform plans and applies."""

import json
import os
import re
import subprocess
import sys

PLAN = "deployment.tfplan"
OPTIONS = ("-input=false", "-no-color", "-lock-timeout=5m")
ACTIONS = (["no-op"], ["read"], ["create"], ["update"], ["delete"],
           ["delete", "create"], ["create", "delete"])


def protected(resource):
    kind, name = resource["type"], resource["name"]
    if kind == "hcloud_server":
        return "module.control_planes" in resource["address"]
    return (kind, name) in {
        ("kubernetes_namespace_v1", "pocket_id"),
        ("bitwarden-secrets_secret", "pocket_id_encryption"),
        ("bitwarden-secrets_secret", "pocket_id_api"),
        ("pocketid_group", "argocd_admins"),
        ("pocketid_client", "argocd"),
        ("bitwarden-secrets_secret", "argocd_client"),
    }


def inspect_plan(plan):
    if (not isinstance(plan, dict) or not isinstance(plan.get("format_version"), str)
            or not re.fullmatch(r"1\.\d+", plan["format_version"])
            or plan.get("errored") is not False or plan.get("complete") is not True
            or not isinstance(plan.get("resource_changes"), list)):
        raise ValueError
    for resource in plan["resource_changes"]:
        if not isinstance(resource, dict) or resource.get("mode") not in ("managed", "data"):
            raise ValueError
        if not all(isinstance(resource.get(key), str) and resource[key].strip()
                   for key in ("address", "type", "name")):
            raise ValueError
        actions = resource["change"]["actions"]
        if actions not in ACTIONS:
            raise ValueError
        if "delete" in actions and protected(resource):
            # Only print a known type. Addresses may include private instance keys.
            sys.exit(f"Deletion or replacement of protected {resource['type']} blocked. "
                     "See the maintenance procedure in docs/operations.md.")


def terraform(command, *args):
    # Even CLI diagnostics can contain credentials. Never forward provider output.
    try:
        return subprocess.run(
            ["terraform", command, *args], check=True, stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if command in ("show", "state") else subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        sys.exit(f"Terraform {command} failed. Reproduce privately to inspect diagnostics.")


def has_managed_resources():
    # A successful pull prints nothing for an absent state. Data sources can
    # survive the last managed instance and need no provider access to remove.
    raw = terraform("state", "pull")
    if raw == b"":
        return False
    try:
        state = json.loads(raw)
        if state["version"] != 4 or not isinstance(state["resources"], list):
            raise ValueError
        for resource in state["resources"]:
            if resource["mode"] not in ("managed", "data") or not isinstance(resource["instances"], list):
                raise ValueError
            if resource["mode"] == "managed" and resource["instances"]:
                return True
        return False
    except (ValueError, KeyError, TypeError, RecursionError):
        sys.exit("Cannot inspect Terraform state. Teardown blocked.")


def run(operation):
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
            inspect_plan(json.loads(terraform("show", "-json", PLAN)))
        except (ValueError, KeyError, TypeError, RecursionError):
            sys.exit("Cannot inspect the saved Terraform plan. Apply blocked.")
    terraform("apply", *OPTIONS, PLAN)


if __name__ == "__main__":
    if sys.argv[1:] == ["check-state"]:
        populated = has_managed_resources()
        if not populated:
            print("No managed instances in this layer. Skipping teardown and provider access.")
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"populated={str(populated).lower()}", file=output)
    else:
        run(os.environ["OPERATION"])
