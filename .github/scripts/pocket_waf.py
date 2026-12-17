"""Manage the Pocket ID enrollment rule in the zone serving its public route."""

import ipaddress
import json
import os
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pocket_enrollment import APPROVAL, approved

REF = "kurza_pocket_id_enrollment"
PHASE = "http_request_firewall_custom"
ENTRY = f"/rulesets/phases/{PHASE}/entrypoint"
PVC = ["kubectl", "-n", "pocket-id", "--request-timeout=30s"]


@cache
def hostname():
    import yaml

    manifest = Path(__file__).resolve().parents[2] / "argocd/workloads/pocket-id/resources.yaml"
    with manifest.open(encoding="utf-8") as stream:
        return manifest_hostname(yaml.safe_load_all(stream))


def manifest_hostname(documents):
    resources = {doc["kind"]: doc["spec"] for doc in documents if doc}
    host, = resources["HTTPRoute"]["hostnames"]
    containers = resources["Deployment"]["template"]["spec"]["containers"]
    url, = [item["value"] for c in containers if c["name"] == "pocket-id"
            for item in c["env"] if item["name"] == "APP_URL"]
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) or url != f"https://{host}":
        raise ValueError("Expected one HTTPS Pocket ID hostname matching APP_URL")
    return host


def rule(addresses, enabled):
    ips = set()
    for line in addresses.splitlines():
        address = line.strip()
        if not address:
            continue
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            # Never include individual lines of a multiline secret in CI logs.
            raise ValueError("Expected one public operator IP per line.") from None
        if not ip.is_global or ip.is_multicast or "%" in address:
            raise ValueError("Expected one public operator IP per line.")
        ips.add(str(ip))
    if not ips:
        raise ValueError("Provide at least one public operator IP.")
    # Keep the single-IP expression compatible with existing enrollment rules.
    exclusions = " and ".join(f"ip.src ne {ip}" for ip in sorted(ips))
    host = hostname()
    return {
        "ref": REF,
        "description": "Pocket ID operator enrollment",
        "action": "block",
        "expression": f'(lower(http.host) in {{"{host}" "{host}."}} and {exclusions})',
        "enabled": enabled,
    }


def cloudflare(method, path, body=None):
    request = Request(
        f"https://api.cloudflare.com/client/v4/zones{path}",
        method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": "Bearer " + os.environ["CF_WAF_TOKEN"],
                 "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code == 404 and method == "GET" and path.endswith(ENTRY):
            return None
        raise
    if not result["success"]:
        raise RuntimeError("Cloudflare rejected the WAF request")
    return result["result"]


@cache
def zone_id(host):
    # Prefer delegated subzones over their parent. Never fall back on API errors.
    while "." in host:
        matches = cloudflare("GET", f"?name={host}")
        if matches:
            zone, = matches
            if (zone["name"] != host or zone["status"] != "active"
                    or not re.fullmatch("[0-9a-f]{32}", zone["id"])):
                raise RuntimeError("Unexpected or inactive Cloudflare zone")
            return zone["id"]
        host = host.split(".", 1)[1]
    raise RuntimeError("No matching Cloudflare zone visible to the Bitwarden WAF token")


def api(method, path, body=None):
    return cloudflare(method, f"/{zone_id(hostname())}{path}", body)


def managed(ruleset):
    rules = ruleset.get("rules", []) if ruleset else []
    matches = [item for item in rules if item.get("ref") == REF]
    if len(matches) > 1:
        raise RuntimeError("Ambiguous enrollment rules")
    return matches[0] if matches else None


def configure(ruleset, enabled):
    desired = rule(os.environ["POCKET_OPERATOR_IP"], enabled)
    current = managed(ruleset)
    if not ruleset:
        api("POST", "/rulesets", {"kind": "zone", "name": "Zone custom rules",
                                  "phase": PHASE, "rules": [desired]})
    else:
        path = f'/rulesets/{ruleset["id"]}/rules'
        if current:
            if current["description"] != desired["description"] or current["action"] != "block":
                raise RuntimeError("Unexpected rule using the enrollment reference")
            update = desired.copy()
            if ruleset["rules"][0] != current:
                update["position"] = {"before": ""}
            if any(current.get(key) != value for key, value in update.items()):
                api("PATCH", path + "/" + current["id"], update)
        else:
            api("POST", path, {**desired, "position": {"before": ""}})
    first = api("GET", ENTRY)["rules"][0]
    if any(first.get(key) != value for key, value in desired.items()):
        raise RuntimeError("Could not verify the first Cloudflare custom rule")


def get_claim():
    raw = subprocess.check_output(PVC + ["get", "pvc", "pocket-id-data",
                                         "--ignore-not-found", "-o", "json"])
    return json.loads(raw) if raw.strip() else None


def record(claim, release):
    meta = claim["metadata"]
    patch = {"metadata": {"resourceVersion": meta["resourceVersion"],
                          "uid": meta["uid"],
                          "annotations": {APPROVAL: meta["uid"] if release else None}}}
    subprocess.run(PVC + ["patch", "pvc", "pocket-id-data", "--type=merge",
                          "-p", json.dumps(patch)], check=True)


def run(mode):
    if mode not in ("bootstrap", "restrict", "release", "adopt"):
        raise ValueError("Unknown Pocket ID enrollment action.")
    claim = get_claim()
    if mode == "restrict" and os.environ.get("CLAIM_UID"):
        if not claim or claim["metadata"]["uid"] != os.environ["CLAIM_UID"]:
            raise RuntimeError("Unexpected PVC. Check the restore target.")
    if mode == "bootstrap" and claim and approved(claim):
        return
    ruleset = api("GET", ENTRY)
    current = managed(ruleset)
    if mode in ("bootstrap", "restrict"):
        if mode == "bootstrap" and claim and not current:
            raise RuntimeError("Unapproved existing PVC. Run restrict or adopt after verifying ownership.")
        configure(ruleset, True)
        if claim and mode == "restrict":
            record(claim, False)
        print("Cloudflare enrollment rule verified.")
        return

    if os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        raise RuntimeError("Start a fresh enrollment dispatch for the current claim.")
    if not claim or claim["metadata"]["uid"] != os.environ["CLAIM_UID"]:
        raise RuntimeError("Unexpected PVC. Verify enrollment again.")
    if claim["status"]["phase"] != "Bound" or claim["metadata"].get("deletionTimestamp"):
        raise RuntimeError("Expected a bound, stable claim.")
    subprocess.run(PVC + ["rollout", "status", "deployment/pocket-id", "--timeout=60s"], check=True)
    if mode == "adopt":
        if current:
            raise RuntimeError("Managed rule exists. Use release.")
        record(claim, True)
        return
    if not current:
        raise RuntimeError("Missing enrollment restriction. Run restrict.")
    if get_claim() != claim:
        raise RuntimeError("Claim changed during verification.")
    if not current["enabled"] or ruleset["rules"][0] != current:
        raise RuntimeError("Rule inactive or out of order. Run restrict or retry Terraform Apply if approved.")
    if current["expression"] != rule(os.environ["POCKET_OPERATOR_IP"], True)["expression"]:
        raise RuntimeError("Operator changed. Run restrict again before release.")
    try:
        configure(ruleset, False)
        record(claim, True)
    except Exception:
        configure(api("GET", ENTRY), True)
        raise


if __name__ == "__main__":
    run(sys.argv[1])
