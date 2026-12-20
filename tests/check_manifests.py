"""Render the effective GitOps manifests using mocked Terraform state."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID

import yaml

import pocket_waf

BOOTSTRAP = Path("terraform/layers/02-bootstrap")
# Independent expectations for the fresh_credentials fixture.
ORGANIZATION = str(UUID(int=1))
PUBLIC_IP = "192.0.2.10"
TARGET = "external-dns.kubernetes.io/target"
DNS = {
    "external-dns": ("api-token", "kurza-infrastructure"),
    "external-dns-melanie": ("api-token-melanie", "tenchi-infrastructure"),
}
POCKET_KEYS = {
    "encryption-key": "/kurza-infrastructure/identity/pocket-id-encryption-key",
    "api-key": "/kurza-infrastructure/identity/pocket-id-provisioning-api-key",
}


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


def iter_resources(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from iter_resources(child)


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
            releases = {r["name"]: r["values"] for r in iter_resources(state["root_module"])
                        if r["type"] == "helm_release"}
            return releases, state["outputs"]
    raise ValueError("Missing fresh_credentials mock state")


def lint(chart, *options):
    command = ("helm", "lint", chart, *options)
    print("Linting", *command, flush=True)
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise ValueError(result.stdout.strip())


def check_chart_layout():
    root = Path("argocd").resolve()
    chart_dirs = sorted(path.parent.resolve() for path in root.rglob("Chart.yaml"))
    require(bool(chart_dirs), "Expected local Helm charts under argocd/")
    for chart_dir in chart_dirs:
        metadata = yaml.safe_load((chart_dir / "Chart.yaml").read_text(encoding="utf-8"))
        require(metadata.get("name") == chart_dir.name,
                f"Chart name {metadata.get('name')!r} must match directory {chart_dir.name!r}")
        for other in chart_dirs:
            if other != chart_dir:
                require(not other.is_relative_to(chart_dir),
                        f"Chart {other} must not be nested inside chart {chart_dir}")


def render_release(release):
    # Pass each values document to Helm in provider order, including yamlencode overrides.
    with tempfile.TemporaryDirectory() as directory:
        chart = release["chart"]
        options = []
        lint_options = []
        if release.get("repository"):
            require(re.fullmatch(r"\d+\.\d+\.\d+", release["version"]), "Expected a pinned chart")
            options.extend(["--repo", release["repository"], "--version", release["version"]])
        else:
            chart = str((BOOTSTRAP / chart).resolve())
        for index, values in enumerate(release["values"]):
            path = Path(directory) / f"{index}.yaml"
            path.write_text(values, encoding="utf-8")
            options.extend(["--values", str(path)])
            lint_options.extend(["--values", str(path)])
        if not release.get("repository"):
            lint(chart, *lint_options)
        return render("helm", "template", release["name"], chart,
                      "--namespace", release["namespace"], *options)


def children(objects, name):
    app = one(objects, "Application", name)["spec"]
    require(app["syncPolicy"]["automated"].get("enabled", True), f"{name} sync disabled")
    sources = app.get("sources", [app.get("source", {})])
    source, = [item for item in sources if "path" in item]
    values = source.get("helm", {}).get("valuesObject")
    return render_release({
        "name": name, "namespace": app["destination"]["namespace"],
        "chart": str(Path(source["path"]).resolve()),
        "values": [yaml.safe_dump(values)] if values is not None else [],
    })


def mappings(resources, namespace, name):
    obj, = [r for r in resources if r["kind"] == "ExternalSecret"
            and r["metadata"]["namespace"] == namespace and r["spec"]["target"]["name"] == name]
    spec = obj["spec"]
    require(spec["secretStoreRef"] == {"name": "aws-ssm", "kind": "ClusterSecretStore"}
            and spec["target"]["creationPolicy"] == "Owner",
            f"Unexpected ExternalSecret store/policy for {namespace}/{name}")
    result = {item["secretKey"]: item["remoteRef"]["key"] for item in spec["data"]}
    require(len(result) == len(spec["data"]), "Duplicate key")
    return result


def check_ingress(resources):
    gateway = one(resources, "Gateway", "public")
    require(gateway["metadata"]["annotations"][TARGET] == PUBLIC_IP, "Incorrect Gateway target")
    listeners = {item["name"]: item for item in gateway["spec"]["listeners"]}
    require(listeners["melanievandegraaf-nl-https"]["hostname"] == "melanievandegraaf.nl",
            "The external portfolio names the apex listener")
    require(listeners["kurza-nl-https"]["hostname"] == "*.kurza.nl", "Identity listener missing")
    params = set()
    for controller, (key, _) in DNS.items():
        token = mappings(resources, controller, "cloudflare-api-token")
        require(token[key].startswith("/kurza-infrastructure/networking/"),
                f"DNS parameter {token[key]} must live under /kurza-infrastructure/networking/")
        params.add(token[key])
        require(token == mappings(resources, "cert-manager", f"cloudflare-{controller}")
                and list(token) == [key], f"Incorrect {controller} credentials")
        for ns, sec_name in ((controller, "cloudflare-api-token"), ("cert-manager", f"cloudflare-{controller}")):
            es, = [r for r in resources if r["kind"] == "ExternalSecret"
                   and r["metadata"]["namespace"] == ns and r["spec"]["target"]["name"] == sec_name]
            require(es["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave") == "-1",
                    f"ExternalSecret {ns}/{sec_name} must sync in wave -1 before Certificates")
        issuer = one(resources, "ClusterIssuer", f"letsencrypt-{controller}")
        solver, = issuer["spec"]["acme"]["solvers"]
        require(solver["dns01"]["cloudflare"]["apiTokenSecretRef"] ==
                {"name": f"cloudflare-{controller}", "key": key}, "Incorrect issuer token")
        for zone in solver["selector"]["dnsZones"]:
            cert = one(resources, "Certificate", zone.replace(".", "-") + "-wildcard")["spec"]
            require(cert["issuerRef"]["name"] == issuer["metadata"]["name"]
                    and cert["dnsNames"] == [zone, "*." + zone], "Incorrect certificate")
            for host in cert["dnsNames"]:
                listener, = [item for item in listeners.values() if item.get("hostname") == host]
                require(listener["tls"]["certificateRefs"][0]["name"] == cert["secretName"],
                        "Incorrect TLS secret")
    require(len(params) == 2, "Cloudflare accounts require distinct credentials")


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
    with tempfile.TemporaryDirectory() as directory:
        for app in apps:
            if app["kind"] != "Application":
                continue
            spec = app["spec"]
            for source in spec.get("sources", [spec.get("source", {})]):
                if "chart" not in source:
                    continue
                helm = source["helm"]
                values = []
                for path in helm.get("valueFiles", []):
                    values.extend(["--values", path.removeprefix("$values/")])
                if "valuesObject" in helm:
                    override = Path(directory) / f"{app['metadata']['name']}-values.yaml"
                    override.write_text(yaml.safe_dump(helm["valuesObject"]), encoding="utf-8")
                    values.extend(["--values", str(override)])
                rendered[app["metadata"]["name"]] = render(
                    "helm", "template", helm["releaseName"], source["chart"],
                    "--repo", source["repoURL"], "--version", source["targetRevision"],
                    "--namespace", spec["destination"]["namespace"], *values,
                )
    for name in DNS:
        check_dns(rendered[name], name)
    return rendered


def check_traefik(traefik):
    pod = one(traefik, "DaemonSet", "traefik")["spec"]["template"]["spec"]
    container, = pod["containers"]
    ports = {(p.get("hostPort"), p["containerPort"]) for p in container["ports"] if p.get("hostPort")}
    require(ports == {(80, 8000), (443, 8443)}, "Unexpected host bindings")
    require(one(traefik, "Service", "traefik")["spec"]["type"] == "ClusterIP"
            and "--providers.kubernetesgateway" in container["args"]
            and f"--providers.kubernetesgateway.statusaddress.ip={PUBLIC_IP}" in container["args"]
            and not any(o["kind"] in {"Gateway", "GatewayClass"} for o in traefik),
            "Traefik must serve the GitOps Gateway on the node IP")


def check_argocd_self_managed(apps, argo, expected_url):
    app = one(apps, "Application", "argocd")
    require("resources-finalizer.argocd.argoproj.io" not in app["metadata"].get("finalizers", []),
            "Self-managed Argo CD Application must not have a resources finalizer")
    require(app["spec"]["syncPolicy"]["automated"]["prune"] is False,
            "Self-managed Argo CD Application must disable automated prune")
    cm = one(argo, "ConfigMap", "argocd-cm")["data"]
    require(cm["url"] == expected_url, "Self-managed Argo CD URL override missing")
    require("oidc.config" not in cm, "oidc.config must remain owned by terraform-identity")
    require(one(argo, "ConfigMap", "argocd-rbac-cm")["data"]["policy.csv"].strip() == "g, argocd-admins, role:admin",
            "Self-managed Argo CD RBAC admin group missing")
    require(not any(o["kind"] in {"ProxyGroup", "Ingress"}
                    or (o["kind"] == "Job" and o["metadata"]["name"] == "argocd-tailscale-cleanup")
                    for o in argo),
            "Bootstrap extraObjects must remain owned by Terraform helm_release")
    require(not any(o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "argocd-server"
                    for o in argo),
            "Argo CD chart must not emit its allow-all argocd-server NetworkPolicy")


def check_network_policies(policies):
    showcase = one(policies, "NetworkPolicy", "showcase-portfolio-isolation")
    require(showcase["metadata"]["namespace"] == "showcase-portfolio"
            and showcase["spec"]["podSelector"] == {}
            and set(showcase["spec"]["policyTypes"]) == {"Ingress", "Egress"}
            and showcase["spec"]["ingress"] == [
                {"from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}]}
            ], "Unexpected showcase-portfolio NetworkPolicy ingress")
    egress_blocks = [item["to"][0]["ipBlock"] for item in showcase["spec"]["egress"] if "ipBlock" in item["to"][0]]
    require(len(egress_blocks) == 1
            and egress_blocks[0]["cidr"] == "0.0.0.0/0"
            and {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"}
            <= set(egress_blocks[0]["except"]),
            "showcase-portfolio egress must block private, tailnet and link-local CIDRs")

    pocket = one(policies, "NetworkPolicy", "pocket-id-ingress")
    require(pocket["metadata"]["namespace"] == "pocket-id"
            and pocket["spec"]["podSelector"] == {"matchLabels": {"app": "pocket-id"}}
            and pocket["spec"]["policyTypes"] == ["Ingress"]
            and pocket["spec"]["ingress"] == [{
                "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}],
                "ports": [{"protocol": "TCP", "port": 1411}],
            }], "Unexpected pocket-id NetworkPolicy")

    argocd_srv = one(policies, "NetworkPolicy", "argocd-server-ingress")
    require(argocd_srv["metadata"]["namespace"] == "argocd"
            and argocd_srv["spec"]["podSelector"] == {"matchLabels": {
                "app.kubernetes.io/name": "argocd-server",
                "app.kubernetes.io/instance": "argocd",
            }}
            and argocd_srv["spec"]["policyTypes"] == ["Ingress"]
            and argocd_srv["spec"]["ingress"] == [{
                "from": [
                    {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "tailscale"}}},
                    {"podSelector": {}},
                ],
                "ports": [{"protocol": "TCP", "port": 8080}],
            }], "Unexpected argocd-server NetworkPolicy")


def check_bitwarden_operator(apps, bw_chart):
    app = one(apps, "Application", "bitwarden-operator")
    require("resources-finalizer.argocd.argoproj.io" not in app["metadata"].get("finalizers", []),
            "Bitwarden operator Application must not have a resources finalizer")
    require(app["spec"]["source"]["helm"]["valuesObject"]["settings"] == {
        "cloudRegion": "",
        "bwApiUrlOverride": "https://api.bitwarden.com",
        "bwIdentityUrlOverride": "https://identity.bitwarden.com",
    }, "Unexpected Bitwarden operator Helm settings")
    require(bool(bw_chart), "Bitwarden operator chart must render Kubernetes resources")


def check_external_secrets(apps, eso_chart, eso_store):
    app = one(apps, "Application", "external-secrets")
    require("resources-finalizer.argocd.argoproj.io" not in app["metadata"].get("finalizers", []),
            "External Secrets operator Application must not have a resources finalizer")
    require(app["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-2",
            "External Secrets operator must sync in wave -2 before ClusterSecretStore")
    require(bool(eso_chart), "External Secrets operator chart must render Kubernetes resources")
    store_app = one(apps, "Application", "external-secrets-store")
    require(store_app["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-1",
            "External Secrets store Application must sync in wave -1")
    store = one(eso_store, "ClusterSecretStore", "aws-ssm")
    aws_cfg = store["spec"]["provider"]["aws"]
    require(aws_cfg["service"] == "ParameterStore" and aws_cfg["region"] == "eu-central-1",
            "ClusterSecretStore must target AWS SSM ParameterStore in eu-central-1")
    require(aws_cfg["auth"]["secretRef"]["accessKeyIDSecretRef"]["namespace"] == "external-secrets"
            and aws_cfg["auth"]["secretRef"]["secretAccessKeySecretRef"]["namespace"] == "external-secrets",
            "ClusterSecretStore auth secret must live in external-secrets namespace")
    allowed = set(store["spec"]["conditions"][0]["namespaces"])
    require(allowed == {"tailscale", "external-dns", "external-dns-melanie", "pocket-id", "cert-manager"},
            "ClusterSecretStore must allowlist only the 5 platform namespaces")


def check_tailscale_operator(apps, ts_chart, ts_platform):
    app = one(apps, "Application", "tailscale-operator")
    require("resources-finalizer.argocd.argoproj.io" not in app["metadata"].get("finalizers", []),
            "Tailscale operator Application must not have a resources finalizer")
    require(bool(app["spec"]["syncPolicy"].get("retry")),
            "Tailscale operator Application must configure sync retries for ExternalSecret CRD startup")
    one(ts_chart, "Deployment", "operator")
    oauth_secret = one(ts_platform, "ExternalSecret", "tailscale-operator-oauth")
    require(oauth_secret["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-1",
            "Tailscale OAuth ExternalSecret must sync before the operator starts")
    oauth = mappings(ts_platform, "tailscale", "operator-oauth")
    require(set(oauth) == {"client_id", "client_secret"} and len(set(oauth.values())) == 2
            and all(v.startswith("/kurza-infrastructure/networking/") for v in oauth.values()),
            "Tailscale OAuth requires two distinct SSM parameters under /kurza-infrastructure/networking/")
    proxy_group = one(ts_platform, "ProxyGroup", "argocd-ingress")
    require(proxy_group["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "1"
            and proxy_group["spec"]["tags"] == ["tag:kurza-k8s-proxy"],
            "Unexpected Argo CD Tailscale ProxyGroup")
    ingress = one(ts_platform, "Ingress", "argocd")
    annotations = ingress["metadata"]["annotations"]
    require(ingress["metadata"]["namespace"] == "argocd"
            and annotations["argocd.argoproj.io/sync-wave"] == "2"
            and annotations["tailscale.com/proxy-group"] == "argocd-ingress"
            and annotations["tailscale.com/tags"] == "tag:kurza-argocd"
            and ingress["spec"]["ingressClassName"] == "tailscale",
            "Unexpected Argo CD Tailscale Ingress")


def main():
    check_chart_layout()
    releases, outputs = bootstrap_state()
    argo = render_release(releases["argocd"])
    require(one(argo, "ConfigMap", "argocd-cm")["data"]["url"] == outputs["argocd_url"]["value"],
            "Argo CD URL override missing")
    require(one(argo, "ConfigMap", "argocd-rbac-cm")["data"]["policy.csv"].strip() == "g, argocd-admins, role:admin",
            "Bootstrap Argo CD RBAC admin group missing")
    require(not any(o["kind"] in {"ProxyGroup", "Ingress"}
                    or (o["kind"] == "Job" and o["metadata"]["name"] == "argocd-tailscale-cleanup")
                    for o in argo),
            "Argo CD bootstrap must not create Tailscale ProxyGroup, Ingress or cleanup Job")
    require(not any(o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "argocd-server" for o in argo),
            "Bootstrap Argo CD must not emit the allow-all argocd-server NetworkPolicy")
    root = render_release(releases["argocd_root"])
    apps = children(root, "infrastructure")
    require(not any(a["kind"] == "Application" and a["metadata"]["name"] == "cloudnative-pg" for a in apps),
            "CloudNativePG must not be installed before an application needs it")
    for name in ("tailscale-operator", "public-ingress", "pocket-id"):
        require(bool(one(apps, "Application", name)["spec"]["syncPolicy"].get("retry")),
                f"{name} must configure sync retries for operator CRD startup")
    require(one(apps, "Application", "showcase-portfolio")["spec"]["project"] == "showcase",
            "Portfolio must use its own project")
    one(apps, "AppProject", "showcase")
    policies = children(apps, "network-policies")
    check_network_policies(policies)
    pocket = children(apps, "pocket-id")
    require(mappings(pocket, "pocket-id", "pocket-id") == POCKET_KEYS, "Swapped identity keys")
    host = pocket_waf.hostname()
    route = one(pocket, "HTTPRoute", "pocket-id")["spec"]
    pod = one(pocket, "Deployment", "pocket-id")["spec"]["template"]["spec"]
    env = {item["name"]: item.get("value") for item in pod["containers"][0]["env"]}
    url = env["APP_URL"]
    require(env.get("ALLOW_USER_SIGNUPS") == "disabled", "Pocket ID must enforce invitation-only signups")
    require(route["hostnames"] == [host] and url == f"https://{host}" == outputs["pocket_id"]["value"]["url"],
            "Route, WAF, identity and APP_URL must agree")
    ingress = children(apps, "public-ingress")
    check_ingress(ingress)
    for listener in one(ingress, "Gateway", "public")["spec"]["listeners"]:
        require(listener["port"] == {"HTTP": 8000, "HTTPS": 8443}[listener["protocol"]],
                "Gateway listener must match the Traefik entrypoint")
    ts_platform = children(apps, "tailscale-operator")
    eso_store = children(apps, "external-secrets-store")
    rendered = render_charts(apps)
    check_bitwarden_operator(apps, rendered["bitwarden-operator"])
    check_external_secrets(apps, rendered["external-secrets"], eso_store)
    check_tailscale_operator(apps, rendered["tailscale-operator"], ts_platform)
    check_traefik(rendered["traefik"])
    check_argocd_self_managed(apps, rendered["argocd"], outputs["argocd_url"]["value"])


if __name__ == "__main__":
    main()
