"""Render the effective GitOps manifests using mocked Terraform state."""

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID

import yaml

import pocket_waf

BOOTSTRAP = Path("terraform/bootstrap")
ARGO_VALUES = BOOTSTRAP / "values/argocd.yaml"
# Independent expectations for the fresh_credentials fixture.
ORGANIZATION = str(UUID(int=1))
PUBLIC_IP = "192.0.2.10"
TARGET = "external-dns.kubernetes.io/target"
DNS = {
    "external-dns": ("api-token", "kurza-infrastructure"),
    "external-dns-melanie": ("api-token-melanie", "tenchi-infrastructure"),
}
POCKET_KEYS = {"encryption-key": str(UUID(int=4)), "api-key": str(UUID(int=5))}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def one(resources, kind, name):
    matches = [r for r in resources if r["kind"] == kind and r["metadata"]["name"] == name]
    require(len(matches) == 1, f"Expected one {kind} {name}, found {len(matches)}")
    return matches[0]


def render(*command):
    print("Rendering", *command, flush=True)
    try:
        output = subprocess.check_output(command, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        raise ValueError(error.stderr.decode(errors="replace").strip()) from error
    resources = [doc for doc in yaml.safe_load_all(output) if doc]
    require(resources and all(obj.get("kind") for obj in resources),
            f"Missing Kubernetes resources from {command}")
    return resources


def bootstrap_state():
    # Keep verbose test state out of CI logs. Never read a live backend.
    fixture = Path("tests/credentials.tftest.hcl")
    result = subprocess.run(
        ["terraform", "test", f"-filter={fixture}", "-verbose", "-json"],
        cwd=BOOTSTRAP, stdout=subprocess.PIPE,
    )
    if result.returncode:
        events = (json.loads(line) for line in result.stdout.splitlines())
        errors = [event["diagnostic"]["summary"] for event in events
                  if event["type"] == "diagnostic" and event["diagnostic"]["severity"] == "error"]
        reason = "; ".join(errors) or f"Run terraform test in {BOOTSTRAP}"
        raise ValueError(f"Mock bootstrap failed. {reason}")
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event["type"] == "test_state" and event["@testrun"] == "fresh_credentials":
            state = event["test_state"]
            releases = {r["name"]: r["values"] for r in state["root_module"]["resources"]
                        if r["type"] == "helm_release"}
            return releases, state["outputs"]
    raise ValueError("Missing fresh_credentials mock state")


def render_release(release):
    # Pass each values document to Helm in provider order, including yamlencode overrides.
    with tempfile.TemporaryDirectory() as directory:
        chart = release["chart"]
        options = []
        if release.get("repository"):
            require(re.fullmatch(r"\d+\.\d+\.\d+", release["version"]), "Expected a pinned chart")
            options.extend(["--repo", release["repository"], "--version", release["version"]])
        else:
            chart = str(BOOTSTRAP / chart)
        for index, values in enumerate(release["values"]):
            path = Path(directory) / f"{index}.yaml"
            path.write_text(values, encoding="utf-8")
            options.extend(["--values", str(path)])
        return render("helm", "template", release["name"], chart,
                      "--namespace", release["namespace"], *options)


def kustomize(source):
    # Append Argo CD's inline patches to a copy, letting kubectl resolve targets and pointers.
    path = Path(source["path"])
    with tempfile.TemporaryDirectory() as directory:
        work = shutil.copytree(path, Path(directory) / "app")
        manifest = work / "kustomization.yaml"
        config = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        config.setdefault("patches", []).extend(source["kustomize"]["patches"])
        manifest.write_text(yaml.safe_dump(config), encoding="utf-8")
        resources = render("kubectl", "kustomize", str(work))
    require("set-by-bootstrap" not in str(resources), f"Unresolved bootstrap placeholder in {path}")
    return resources


def application_source(resources, name):
    spec = one(resources, "Application", name)["spec"]
    automated = spec["syncPolicy"]["automated"]
    require(automated.get("enabled", True) is True, f"Automated sync disabled for {name}")
    return spec["source"]


def check_secrets(resources, secret_name, expected):
    secrets = [r for r in resources if r["kind"] == "BitwardenSecret"]
    require(sorted(r["metadata"]["namespace"] for r in secrets) == sorted(expected),
            f"Unexpected BitwardenSecret namespaces for {secret_name}")
    for secret in secrets:
        namespace = secret["metadata"]["namespace"]
        spec = secret["spec"]
        mappings = {item["secretKeyName"]: item["bwSecretId"] for item in spec["map"]}
        require(spec["organizationId"] == ORGANIZATION and spec["secretName"] == secret_name
                and spec["onlyMappedSecrets"] is True
                and spec["authToken"] == {"secretName": "bitwarden-auth", "secretKey": "token"}
                and len(mappings) == len(spec["map"]) and mappings == expected[namespace],
                f"Incorrect Bitwarden mapping for {namespace}/{secret_name}")


def check_ingress(resources):
    gateway = one(resources, "Gateway", "public")
    require(gateway["metadata"]["annotations"][TARGET] == PUBLIC_IP, "Incorrect Gateway target")
    # Use cert-manager as the reference for the two rotating DNS token IDs.
    cert, = [r["spec"] for r in resources if r["kind"] == "BitwardenSecret"
             and r["metadata"]["namespace"] == "cert-manager"]
    ids = {item["secretKeyName"]: item["bwSecretId"] for item in cert["map"]}
    require(len(ids) == len({UUID(value) for value in ids.values()}) == len(DNS),
            "Expected two distinct Cloudflare token UUIDs")
    expected = {namespace: {key: ids[key]} for namespace, (key, _) in DNS.items()}
    check_secrets(resources, "cloudflare-api-token", {"cert-manager": ids, **expected})


def check_dns(resources, name):
    key, owner = DNS[name]
    one(resources, "ClusterRole", name)
    binding = one(resources, "ClusterRoleBinding", f"{name}-viewer")
    account = one(resources, "ServiceAccount", name)
    deployment = one(resources, "Deployment", name)
    pod = deployment["spec"]["template"]["spec"]
    require(binding["roleRef"]["kind"] == "ClusterRole" and binding["roleRef"]["name"] == name
            and binding["subjects"] == [{"kind": "ServiceAccount", "name": name, "namespace": name}]
            and account["metadata"]["namespace"] == deployment["metadata"]["namespace"] == name
            and pod["serviceAccountName"] == name, f"Incorrect {name} RBAC")
    container, = [c for c in pod["containers"] if c["name"] == "external-dns"]
    token, = [e for e in container["env"] if e["name"] == "CF_API_TOKEN"]
    owners = [a for a in container["args"] if a.startswith("--txt-owner-id=")]
    require(token["valueFrom"]["secretKeyRef"] == {"name": "cloudflare-api-token", "key": key}
            and owners == [f"--txt-owner-id={owner}"], f"Incorrect {name} token or TXT owner")


def render_charts(apps):
    rendered = {}
    for app in apps:
        if app["kind"] != "Application":
            continue
        spec = app["spec"]
        for source in spec.get("sources", [spec.get("source", {})]):
            if "chart" not in source:
                continue
            helm = source["helm"]
            values = []
            for path in helm["valueFiles"]:
                values.extend(["--values", path.removeprefix("$values/")])
            rendered[app["metadata"]["name"]] = render(
                "helm", "template", helm["releaseName"], source["chart"],
                "--repo", source["repoURL"], "--version", source["targetRevision"],
                "--namespace", spec["destination"]["namespace"], *values,
            )
    for name in DNS:
        check_dns(rendered[name], name)


def check_cleanup(resources, renovate, values):
    job = one(resources, "Job", "argocd-tailscale-cleanup")
    pod = job["spec"]["template"]["spec"]
    images = [c["image"] for c in pod["initContainers"] + pod["containers"]]
    require(len(images) == 4 and len(set(images)) == 1, "Expected four matching cleanup images")
    image, tag = images[0].rsplit(":", 1)
    require(image == "registry.k8s.io/kubectl" and re.fullmatch(r"v\d+\.\d+\.\d+", tag),
            "Expected a pinned kubectl image")
    require("custom.regex" in renovate["enabledManagers"], "Renovate regex manager disabled")
    manager, = [m for m in renovate["customManagers"] if m.get("depNameTemplate") == image
                and m["customType"] == "regex" and m["datasourceTemplate"] == "docker"
                and ARGO_VALUES.as_posix() in m["managerFilePatterns"]]
    pattern, = manager["matchStrings"]
    pattern = pattern.replace("(?<currentValue>", "(?P<currentValue>")
    tags = [match["currentValue"] for match in re.finditer(pattern, values)]
    require(tags == [tag] * 4, "Renovate must discover all four cleanup images")


def check_hostname(pocket, output_url):
    url = f"https://{pocket_waf.hostname()}"
    require(output_url == url == f"https://{pocket_waf.manifest_hostname(pocket)}",
            "Pocket ID route, APP_URL, WAF and bootstrap output must agree")
    # Restore delegates public checks to the enrollment workflow.
    workflows = Path(".github/workflows")
    enrollment = yaml.safe_load((workflows / "pocket-id-enrollment.yml").read_text(encoding="utf-8"))
    job = enrollment["jobs"]["enrollment"]
    require(job["uses"] == "./.github/workflows/terraform-layer.yml"
            and job["with"]["layer"] == "identity" and job["with"]["enrollment"] == "${{ inputs.action }}",
            "Restore enrollment must run the identity probes")
    layer = yaml.safe_load((workflows / "terraform-layer.yml").read_text(encoding="utf-8"))
    probe, = [step["run"] for step in layer["jobs"]["apply"]["steps"] if step.get("id") == "pocket"]
    check_probes(probe, url)


def check_probes(probe, url):
    discovery = ".well-known/openid-configuration"
    urls = re.findall(r"""\bcurl\b[^\n]*?(https?://[^\s'"]+)""", probe)
    require(urls == [f"{url}/$path", f"{url}/{discovery}"]
            and f"for path in setup {discovery}; do" in probe, "Incorrect Pocket ID workflow probes")


def main():
    releases, outputs = bootstrap_state()
    argo = render_release(releases["argocd"])
    require(one(argo, "ConfigMap", "argocd-cm")["data"]["url"] == outputs["argocd_url"]["value"],
            "Argo CD URL override missing")
    check_cleanup(argo, json.loads(Path("renovate.json").read_text(encoding="utf-8")),
                  ARGO_VALUES.read_text(encoding="utf-8"))
    check_secrets(render_release(releases["tailscale_credentials"]), "operator-oauth",
                  {"tailscale": {"client_id": str(UUID(int=2)), "client_secret": str(UUID(int=3))}})

    root = render_release(releases["argocd_root"])
    root_source = application_source(root, "infrastructure")
    apps = kustomize(root_source)
    pocket_source = application_source(apps, "pocket-id")
    pocket = kustomize(pocket_source)
    check_secrets(pocket, "pocket-id", {"pocket-id": POCKET_KEYS})
    identity = outputs["pocket_id"]["value"]
    require(identity["api_key_secret_id"] == POCKET_KEYS["api-key"], "Incorrect identity API key reference")
    check_hostname(pocket, identity["url"])
    ingress = application_source(apps, "public-ingress")
    base = render("kubectl", "kustomize", ingress["path"])
    require(one(base, "Gateway", "public")["metadata"]["annotations"][TARGET] != PUBLIC_IP,
            "Mock IP must differ from the unpatched Gateway target")
    check_ingress(kustomize(ingress))
    render_charts(apps)

    # Keep standalone coverage for any additional local Kustomizations.
    checked = {Path(source["path"]) for source in (root_source, pocket_source, ingress)}
    for manifest in Path("argocd").rglob("kustomization.yaml"):
        if manifest.parent not in checked:
            render("kubectl", "kustomize", str(manifest.parent))


if __name__ == "__main__":
    main()
