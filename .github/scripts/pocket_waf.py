"""Manage the Pocket ID enrollment rule in the zone serving its public route."""

import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from functools import cache
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from pocket import APPROVAL_ANNOTATION as APPROVAL, approved


REF = "kurza_pocket_id_enrollment"
PHASE = "http_request_firewall_custom"
ENTRY = f"/rulesets/phases/{PHASE}/entrypoint"
PVC = ["kubectl", "-n", "pocket-id", "--request-timeout=30s"]


@cache
def _file_hostname():
    path = Path(__file__).resolve().parents[2] / "argocd/charts/pocket-id/pocket-host.txt"
    host = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host):
        raise ValueError("Invalid Pocket ID host")
    return host


def hostname():
    override = os.environ.get("POCKET_HOST", "").strip()
    if override:
        if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", override):
            raise ValueError("Invalid Pocket ID host")
        return override
    return _file_hostname()


def rule_ref():
    return os.environ.get("WAF_RULE_REF", REF).strip() or REF


def approval_annotation():
    return os.environ.get("ENROLLMENT_ANNOTATION", APPROVAL).strip() or APPROVAL


def rule(addresses, enabled):
    ips = set()
    cidrs = set()
    for line in addresses.lstrip("\ufeff").splitlines():
        address = line.strip()
        if not address:
            continue
        if "%" in address:
            raise ValueError("Expected one public operator IP or IPv6 /64 CIDR per line.")
        if "/" in address:
            try:
                net = ipaddress.ip_network(address, strict=False)
            except ValueError:
                # Never include individual lines of a multiline secret in CI logs.
                raise ValueError("Expected one public operator IP or IPv6 /64 CIDR per line.") from None
            if net.version != 6 or net.prefixlen != 64 or not net.is_global or net.is_multicast:
                raise ValueError("Expected one public operator IP or IPv6 /64 CIDR per line.")
            cidrs.add(str(net))
            continue
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            # Never include individual lines of a multiline secret in CI logs.
            raise ValueError("Expected one public operator IP or IPv6 /64 CIDR per line.") from None
        if not ip.is_global or ip.is_multicast:
            raise ValueError("Expected one public operator IP or IPv6 /64 CIDR per line.")
        ips.add(str(ip))
    if not ips and not cidrs:
        raise ValueError("Provide at least one public operator IP or IPv6 /64 CIDR.")
    # Keep single-IP expressions compatible with existing enrollment rules, and use
    # Cloudflare's `not ip.src in {...}` syntax for IPv6 /64 CIDRs.
    clauses = [f"ip.src ne {ip}" for ip in sorted(ips)]
    if cidrs:
        clauses.append(f"not ip.src in {{{' '.join(sorted(cidrs))}}}")
    exclusions = " and ".join(clauses)
    host = hostname()
    return {
        "ref": rule_ref(),
        "description": os.environ.get("WAF_RULE_DESCRIPTION", "Pocket ID operator enrollment"),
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
    raise RuntimeError("No matching Cloudflare zone visible to the SSM WAF token")


def api(method, path, body=None):
    return cloudflare(method, f"/{zone_id(hostname())}{path}", body)


def managed(ruleset):
    rules = ruleset.get("rules", []) if ruleset else []
    target_ref = rule_ref()
    matches = [item for item in rules if item.get("ref") == target_ref]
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
    annotation = approval_annotation()
    patch = {"metadata": {"resourceVersion": meta["resourceVersion"],
                          "uid": meta["uid"],
                          "annotations": {annotation: meta["uid"] if release else None}}}
    subprocess.run(PVC + ["patch", "pvc", "pocket-id-data", "--type=merge",
                          "-p", json.dumps(patch)], check=True)


def stable_claim(claim, uid):
    if not uid or not claim or claim["metadata"]["uid"] != uid:
        raise RuntimeError("Unexpected PVC. Check the target installation.")
    if claim["status"]["phase"] != "Bound" or claim["metadata"].get("deletionTimestamp"):
        raise RuntimeError("Expected a bound, stable claim.")


def healthy(uid):
    subprocess.run(PVC + ["wait", "--for=create", "deployment/pocket-id", "--timeout=300s"], check=True)
    subprocess.run(PVC + ["rollout", "status", "deployment/pocket-id", "--timeout=300s"], check=True)
    subprocess.run(PVC + ["exec", "deploy/pocket-id", "--", "/app/pocket-id", "healthcheck"], check=True)
    claim = get_claim()
    stable_claim(claim, uid)
    return claim


def run(mode):
    if mode == "pause":
        stable_claim(get_claim(), os.environ["CLAIM_UID"])
        return
    if mode not in ("bootstrap", "restrict", "release", "adopt"):
        raise ValueError("Unknown Pocket ID enrollment action.")
    claim = get_claim()
    if mode == "restrict":
        if not claim or claim["metadata"]["uid"] != os.environ["CLAIM_UID"]:
            raise RuntimeError("Unexpected PVC. Check the restore target.")
    annotation = approval_annotation()
    if mode == "bootstrap" and claim and approved(claim, annotation=annotation):
        return
    ruleset = api("GET", ENTRY)
    current = managed(ruleset)
    if mode in ("bootstrap", "restrict"):
        if mode == "bootstrap" and claim and not current:
            raise RuntimeError("Unapproved existing PVC. Verify ownership and run restrict before retrying.")
        configure(ruleset, True)
        if claim and mode == "restrict":
            record(claim, False)
        print("Cloudflare enrollment rule verified.")
        return

    if os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        raise RuntimeError("Start a fresh enrollment dispatch for the current claim.")
    stable_claim(claim, os.environ["CLAIM_UID"])
    if healthy(os.environ["CLAIM_UID"]) != claim:
        raise RuntimeError("Claim changed during verification.")
    if mode == "adopt":
        if current:
            raise RuntimeError("Managed rule exists. Use release.")
        record(claim, True)
        return
    if not current:
        raise RuntimeError("Missing enrollment restriction. Run restrict.")
    if not current["enabled"] or ruleset["rules"][0] != current:
        raise RuntimeError("Rule inactive or out of order. Run restrict or retry Deploy if approved.")
    if current["expression"] != rule(os.environ["POCKET_OPERATOR_IP"], True)["expression"]:
        raise RuntimeError("Operator changed. Run restrict again before release.")
    try:
        configure(ruleset, False)
        record(claim, True)
    except Exception:
        configure(api("GET", ENTRY), True)
        raise


def probe(path, expected):
    for attempt in range(30):
        result = subprocess.run(["curl", "-s", "-o", os.devnull, "-w", "%{http_code}",
                                 "--max-time", "10", f"https://{hostname()}/{path}"],
                                stdout=subprocess.PIPE, text=True)
        if result.returncode == 0 and result.stdout == expected:
            return
        if expected == "403" and result.returncode == 0 and not result.stdout.startswith("5"):
            break
        if attempt < 29:
            time.sleep(10)
    sys.exit(f"Expected HTTP {expected} for /{path}. Check the enrollment restriction and DNS.")


def verify():
    mode = os.getenv("MODE", "bootstrap")
    subprocess.run(PVC + ["wait", "--for=create", "pvc/pocket-id-data", "--timeout=300s"], check=True)
    claim = get_claim()
    if not claim:
        sys.exit("Pocket ID claim missing.")
    uid = claim["metadata"]["uid"] if mode == "bootstrap" else os.environ["CLAIM_UID"]
    if mode != "restrict":
        subprocess.run(PVC + ["wait", "--for=jsonpath={.status.phase}=Bound",
                              "pvc/pocket-id-data", "--timeout=300s"], check=True)
        claim = healthy(uid)
    # Restriction must still be possible while the application is down.
    if claim["metadata"]["uid"] != uid:
        sys.exit("Pocket ID claim changed during verification.")
    annotation = approval_annotation()
    if not approved(claim, annotation=annotation):
        if mode in {"release", "adopt", "reconcile-identity"}:
            sys.exit("Pocket ID approval was lost. Restrict access and inspect the claim.")
        if mode == "restrict" and (claim["metadata"].get("annotations") or {}).get(annotation):
            sys.exit("Unexpected approval after restriction")
        probe("signup/setup", "403")
        probe(".well-known/openid-configuration", "403")
        print("Public access blocked. Complete administrator enrollment to provision SSO.")
        result = False
    else:
        if mode == "restrict":
            sys.exit("Unexpected approval after restriction")
        probe(".well-known/openid-configuration", "200")
        result = True
    latest = get_claim()
    if mode != "restrict":
        stable_claim(latest, uid)
    if not latest or latest["metadata"]["uid"] != uid or approved(latest, annotation=annotation) != result:
        sys.exit("Pocket ID claim or approval changed during public checks.")
    return result


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        os.environ["KUBECONFIG"] = str(Path(work) / "config")
        with open(os.environ["KUBECONFIG"], "wb") as target:
            # Keep emergency restriction independent of Terraform modules and providers.
            if os.getenv("MODE", "bootstrap") != "bootstrap":
                uri = f"s3://{os.environ['TF_STATE_BUCKET']}/cluster/terraform.tfstate"
                raw = subprocess.check_output(["aws", "s3", "cp", uri, "-", "--only-show-errors"])
                try:
                    state = json.loads(raw)
                    if state["version"] != 4:
                        raise ValueError
                    target.write(state["outputs"]["kubeconfig"]["value"].encode())
                except (ValueError, KeyError, TypeError, AttributeError):
                    sys.exit("Unable to read cluster credentials from state.")
            else:
                subprocess.run(["terraform", "-chdir=terraform/layers/01-cluster", "output", "-raw", "kubeconfig"],
                               stdout=target, check=True)
            if not target.tell():
                sys.exit("Empty cluster credentials")
        if sys.argv[1] == "verify":
            with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                print(f"approved={str(verify()).lower()}", file=out)
        else:
            run(sys.argv[1])
