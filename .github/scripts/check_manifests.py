"""Render the GitOps applications without cluster credentials."""

import subprocess
from pathlib import Path

import yaml


def render(*command):
    print("Rendering", *command, flush=True)
    output = subprocess.check_output(command)
    resources = [doc for doc in yaml.safe_load_all(output) if doc]
    if not resources or any(not obj.get("kind") for obj in resources):
        raise ValueError(f"Missing Kubernetes resources from {command}")
    return resources


for manifest in Path("argocd").rglob("kustomization.yaml"):
    resources = render("kubectl", "kustomize", str(manifest.parent))
    for resource in resources:
        if resource["kind"] != "Application":
            continue
        spec = resource["spec"]
        for source in spec.get("sources", [spec.get("source", {})]):
            if "chart" not in source:
                continue
            helm = source["helm"]
            values = []
            for path in helm["valueFiles"]:
                values.extend(["--values", path.removeprefix("$values/")])
            render(
                "helm", "template", helm["releaseName"], source["chart"],
                "--repo", source["repoURL"], "--version", source["targetRevision"],
                "--namespace", spec["destination"]["namespace"], *values,
            )

render(
    "helm", "template", "tailscale-credentials",
    "terraform/bootstrap/charts/tailscale-credentials",
    "--namespace", "tailscale",
    "--set", "organizationId=test,clientId=test,clientSecret=test",
)

render(
    "helm", "template", "argocd-root",
    "terraform/bootstrap/charts/argocd-root",
    "--namespace", "argocd",
    "--set", "organizationId=test,publicIPv4=192.0.2.1,encryptionKeySecretId=test,apiKeySecretId=test",
)
