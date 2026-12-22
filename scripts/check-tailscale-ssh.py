#!/usr/bin/env python3
"""Verify a fresh root session using only Tailscale SSH."""

import argparse
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def target(status, hostname, ci, *, ci_tag="tag:ci", node_tag="tag:kurza-cluster"):
    if status["BackendState"] != "Running":
        sys.exit("Connect to the tailnet first.")
    tags = status["Self"].get("Tags") or []
    if tags != ([ci_tag] if ci else []):
        sys.exit(f"Expected only {ci_tag} in CI or an untagged operator device.")
    matches = [
        peer for peer in status["Peer"].values()
        if peer["DNSName"].rstrip(".").lower() == hostname.rstrip(".").lower()
        and peer["Online"] and node_tag in (peer.get("Tags") or [])
    ]
    if not hostname.rstrip(".") or len(matches) != 1:
        sys.exit("Expected one online cluster peer matching the full MagicDNS name.")
    peer = matches[0]
    for address in peer["TailscaleIPs"]:
        ip = ipaddress.ip_address(address)
        if ip in ipaddress.ip_network("100.64.0.0/10"):
            break
    else:
        sys.exit("Missing tailnet IPv4 address.")
    for key in peer.get("sshHostKeys") or []:
        if re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", key):
            return str(ip), key
    sys.exit("Missing Tailscale SSH host key.")


def probe(hostname, ci, previous, *, ci_tag="tag:ci", node_tag="tag:kurza-cluster"):
    status = json.loads(subprocess.check_output(["tailscale", "status", "--json"], timeout=15))
    address, key = target(status, hostname, ci, ci_tag=ci_tag, node_tag=node_tag)
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, "known_hosts").write_text(f"{address} {key}\n", encoding="ascii")
        # Ignore local sessions, identity files and agents. Only SSH "none"
        # authentication may succeed, with a host key from the coordination server.
        result = subprocess.run([
            "ssh", "-F", "none", "-T", "-n", "-o", "BatchMode=yes",
            "-o", "PreferredAuthentications=none", "-o", "StrictHostKeyChecking=yes",
            "-o", "GlobalKnownHostsFile=none", "-o", "UserKnownHostsFile=known_hosts",
            "-o", "ConnectTimeout=15", f"root@{address}",
            "id -u && systemctl show -p InvocationID --value tailscaled",
        ], cwd=directory, stdout=subprocess.PIPE, text=True, check=True,
            # Only show interactive check URLs to a local operator.
            stderr=subprocess.DEVNULL if ci else None, timeout=30 if ci else 150)
    lines = result.stdout.splitlines()
    if len(lines) != 2 or lines[0] != "0" or not re.fullmatch("[0-9a-f]{32}", lines[1]):
        sys.exit("Could not confirm root and the tailscaled service invocation.")
    if lines[1] == previous:
        sys.exit("Fresh SSH session succeeded but tailscaled has not restarted.")
    return lines[1]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hostname", help="control_plane_hostname from cluster state")
    parser.add_argument("--ci", action="store_true", help="require the profile CI runner tag")
    parser.add_argument("--profile", choices=["production", "test-ephemeral"], default="production")
    parser.add_argument("--after-restart", metavar="ID", help="previous tailscaled invocation ID")
    args = parser.parse_args()
    if args.after_restart is not None and not re.fullmatch("[0-9a-f]{32}", args.after_restart):
        parser.error("Expected a 32-character lowercase hexadecimal invocation ID.")
    try:
        from pocket import load_local_profile
        ts = load_local_profile(args.profile)["tailscale"]
        invocation = probe(args.hostname, args.ci, args.after_restart,
                           ci_tag=ts["ciTag"], node_tag=ts["nodeTag"])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        sys.exit("Tailscale SSH verification failed. Check local status, access policy and node logs.")
    print(f"Fresh Tailscale SSH root session succeeded. tailscaled invocation ID {invocation}")
