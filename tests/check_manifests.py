"""Render the effective GitOps manifests using mocked Terraform state."""

import json
import re
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID

import yaml

import cleanup_bootstrap
import pocket_waf

BOOTSTRAP = Path("terraform/layers/02-bootstrap")
GATEWAY_API_KUSTOMIZATION = Path("terraform/layers/01-cluster/gateway-api/kustomization.yaml.tpl")
ARGOCD_ROOT_TEMPLATES = Path("argocd/root/templates")
ARGOCD_RESOURCES_FINALIZER = "resources-finalizer.argocd.argoproj.io"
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


def bootstrap_state(run_name: str | None = "fresh_credentials"):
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
    states = {}
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event["type"] == "test_state":
            state = event["test_state"]
            releases = {r["name"]: r["values"] for r in iter_resources(state["root_module"])
                        if r["type"] == "helm_release"}
            states[event["@testrun"]] = (releases, state["outputs"])
    if run_name is None:
        return states
    if run_name not in states:
        raise ValueError(f"Missing {run_name} mock state")
    return states[run_name]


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


def check_gateway_api_kustomization(path: Path = GATEWAY_API_KUSTOMIZATION):
    require(path.is_file(), f"Missing Gateway API kustomization template: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    require(isinstance(data, dict) and data.get("kind") == "Kustomization",
            f"{path} must define a Kustomization manifest")
    resources = data.get("resources")
    require(isinstance(resources, list) and any(isinstance(r, str) and r.endswith("/standard-install.yaml") for r in resources),
            f"{path} must reference standard-install.yaml so all Gateway API standard-channel CRDs are installed")


def check_root_application_finalizers(
    templates_dir: Path = ARGOCD_ROOT_TEMPLATES,
    allowlist: frozenset[str] = cleanup_bootstrap.NON_FINALIZED_APPLICATIONS,
):
    template_files = sorted(templates_dir.glob("*.yaml"))
    require(bool(template_files), f"Expected Argo CD root templates under {templates_dir}")
    omitted: set[str] = set()
    seen_apps: set[str] = set()
    for path in template_files:
        header = path.read_text(encoding="utf-8").split("\nspec:", 1)[0]
        cleaned_lines = [line for line in header.splitlines() if not line.lstrip().startswith("{{")]
        doc = yaml.safe_load("\n".join(cleaned_lines))
        if not isinstance(doc, dict) or doc.get("kind") != "Application":
            continue
        metadata = doc.get("metadata") or {}
        name = metadata.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path} Application is missing metadata.name")
        seen_apps.add(name)
        finalizers = metadata.get("finalizers") or []
        if ARGOCD_RESOURCES_FINALIZER not in finalizers:
            omitted.add(name)

    require(bool(seen_apps), f"No Argo CD Application templates found under {templates_dir}")
    unexpected = sorted(omitted - allowlist)
    stale = sorted(allowlist - omitted)
    require(
        not unexpected,
        f"Argo CD Application(s) omitting {ARGOCD_RESOURCES_FINALIZER} must be handled in "
        f"cleanup_bootstrap.NON_FINALIZED_APPLICATIONS: {unexpected}",
    )
    require(
        not stale,
        f"Stale entry in cleanup_bootstrap.NON_FINALIZED_APPLICATIONS (app now has finalizer or was removed): {stale}",
    )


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


def check_daemonset_hostport_rollout(resources):
    for resource in resources:
        if resource.get("kind") != "DaemonSet":
            continue
        name = resource["metadata"]["name"]
        pod_spec = resource["spec"]["template"]["spec"]
        containers = [*pod_spec.get("initContainers", []), *pod_spec.get("containers", [])]
        has_host_port = any(
            port.get("hostPort")
            for container in containers
            for port in container.get("ports", [])
        )
        if not has_host_port:
            continue
        strategy = resource["spec"].get("updateStrategy") or {}
        rolling = strategy.get("rollingUpdate") or {}
        max_unavailable = rolling.get("maxUnavailable")
        max_surge = rolling.get("maxSurge")
        require(
            strategy.get("type") == "RollingUpdate"
            and isinstance(max_unavailable, int)
            and not isinstance(max_unavailable, bool)
            and max_unavailable >= 1
            and isinstance(max_surge, int)
            and not isinstance(max_surge, bool)
            and max_surge == 0,
            f"DaemonSet {name} uses hostPort and must set "
            f"updateStrategy.rollingUpdate maxUnavailable>=1 and maxSurge==0 "
            f"(got {strategy!r})",
        )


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


def check_dmc_init(resources):
    route = one(resources, "HTTPRoute", "dmc-init")
    require(
        route["metadata"]["namespace"] == "declarative-machine-config"
        and route["spec"]["hostnames"] == ["init.kurza.nl"]
        and route["spec"]["parentRefs"][0]["sectionName"] == "kurza-nl-https"
        and route["metadata"]["labels"].get("infrastructure.kurza.nl/public-dns") == "true",
        "Unexpected declarative-machine-config HTTPRoute",
    )
    policy = one(resources, "NetworkPolicy", "dmc-init-ingress")
    require(
        policy["metadata"]["namespace"] == "declarative-machine-config"
        and set(policy["spec"]["policyTypes"]) == {"Ingress", "Egress"}
        and policy["spec"]["egress"] == []
        and policy["spec"]["ingress"] == [{
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}],
        }],
        "Unexpected declarative-machine-config NetworkPolicy",
    )
    cm = one(resources, "ConfigMap", "dmc-init-static")["data"]
    for key in ("nginx.conf", "index.html", "install.sh", "install.ps1"):
        require(key in cm and bool(cm[key].strip()), f"Missing {key} in dmc-init-static ConfigMap")
    require("https://github.com/KurzaCationer/dmc-state" in cm["install.sh"], "install.sh wrapper missing dmc-state default")
    require("https://github.com/KurzaCationer/dmc-state" in cm["install.ps1"], "install.ps1 wrapper missing dmc-state default")
    require("https://init.kurza.nl/sh" in cm["index.html"] and "https://init.kurza.nl/ps1" in cm["index.html"],
            "index.html missing init.kurza.nl bootstrap commands")
    for marker in ('data-platform-btn="linux"', 'data-platform-btn="powershell"', 'data-platform-btn="cmd"', 'id="toggle-all"'):
        require(marker in cm["index.html"], f"index.html missing platform control {marker}")
    require("try_files /index.html =404;" in cm["nginx.conf"] and "alias /srv/www/index.html;" not in cm["nginx.conf"],
            "nginx.conf must serve / via root + try_files instead of alias to avoid 500 ENOTDIR")


def check_legacy_migration(argocd_url):
    """Ensure argocd/root renders identically with the live cluster's legacy 4-key valuesObject."""
    legacy_values = {
        "publicIPv4": PUBLIC_IP,
        "encryptionKeyParameterName": POCKET_KEYS["encryption-key"],
        "apiKeyParameterName": POCKET_KEYS["api-key"],
        "argocdUrl": argocd_url,
    }
    apps = render_release({
        "name": "infrastructure",
        "namespace": "argocd",
        "chart": str(Path("argocd/root").resolve()),
        "values": [yaml.safe_dump(legacy_values)],
    })
    app_names = {a["metadata"]["name"] for a in apps if a["kind"] == "Application"}
    require("external-dns-melanie" in app_names, "Legacy migration dropped external-dns-melanie")
    require("showcase-portfolio" in app_names, "Legacy migration dropped showcase-portfolio")
    require("declarative-machine-config" in app_names, "Legacy migration dropped declarative-machine-config")
    require("rehearsal-probe" not in app_names, "Legacy migration must not include rehearsal-probe")
    one(apps, "AppProject", "showcase")
    for app in apps:
        if app["kind"] != "Application":
            continue
        spec = app["spec"]
        for source in spec.get("sources", [spec.get("source", {})]):
            if "KurzaCationer/infrastructure" in source.get("repoURL", ""):
                require(source.get("targetRevision") == "main",
                        f"Legacy migration Application {app['metadata']['name']} must target main")

    ingress = children(apps, "public-ingress")
    check_ingress(ingress)
    listeners = one(ingress, "Gateway", "public")["spec"]["listeners"]
    https_listeners = [item for item in listeners if item["protocol"] == "HTTPS"]
    certs = [r for r in ingress if r["kind"] == "Certificate"]
    issuers = [r for r in ingress if r["kind"] == "ClusterIssuer"]
    dns_secrets = [r for r in ingress if r["kind"] == "ExternalSecret"]
    require(len(https_listeners) == 6, f"Expected 6 HTTPS listeners during migration, got {len(https_listeners)}")
    require(len(certs) == 3, f"Expected 3 Certificates during migration, got {len(certs)}")
    require(len(issuers) == 2, f"Expected 2 ClusterIssuers during migration, got {len(issuers)}")
    require(len(dns_secrets) == 4, f"Expected 4 DNS ExternalSecrets during migration, got {len(dns_secrets)}")

    policies = children(apps, "network-policies")
    check_network_policies(policies)
    pocket = children(apps, "pocket-id")
    require(mappings(pocket, "pocket-id", "pocket-id") == POCKET_KEYS, "Legacy migration swapped Pocket ID keys")
    require(one(pocket, "HTTPRoute", "pocket-id")["spec"]["hostnames"] == ["auth.kurza.nl"],
            "Legacy migration changed Pocket ID hostname")
    dmc_init = children(apps, "declarative-machine-config")
    check_dmc_init(dmc_init)
    eso_store = children(apps, "external-secrets-store")
    ts_platform = children(apps, "tailscale-operator")
    rendered = render_charts(apps)
    for objects in rendered.values():
        check_daemonset_hostport_rollout(objects)
    check_external_secrets(apps, rendered["external-secrets"], eso_store)
    check_tailscale_operator(apps, rendered["tailscale-operator"], ts_platform)
    check_traefik(rendered["traefik"])
    check_argocd_self_managed(apps, rendered["argocd"], argocd_url)


def check_recovery_test(releases, outputs):
    sha = "a" * 40
    root = render_release(releases["argocd_root"])
    apps = children(root, "infrastructure")
    app_names = {a["metadata"]["name"] for a in apps if a["kind"] == "Application"}
    require("external-dns-melanie" not in app_names, "recovery-test must omit external-dns-melanie")
    require("showcase-portfolio" not in app_names, "recovery-test must omit showcase-portfolio")
    require("declarative-machine-config" not in app_names, "recovery-test must omit declarative-machine-config")
    require(not any(a["kind"] == "AppProject" and a["metadata"]["name"] == "showcase" for a in apps),
            "recovery-test must omit showcase AppProject")
    require("rehearsal-probe" in app_names, "recovery-test must include rehearsal-probe")

    for app in apps:
        if app["kind"] != "Application":
            continue
        spec = app["spec"]
        for source in spec.get("sources", [spec.get("source", {})]):
            if "KurzaCationer/infrastructure" in source.get("repoURL", ""):
                require(source.get("targetRevision") == sha,
                        f"recovery-test Application {app['metadata']['name']} must pin targetRevision to SHA")

    policies = children(apps, "network-policies")
    require(not any(o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "showcase-portfolio-isolation"
                    for o in policies),
            "recovery-test must omit showcase-portfolio-isolation NetworkPolicy")

    pocket = children(apps, "pocket-id")
    require(mappings(pocket, "pocket-id", "pocket-id") == {
        "encryption-key": "/kurza-recovery-test/identity/pocket-id-encryption-key",
        "api-key": "/kurza-recovery-test/identity/pocket-id-provisioning-api-key",
    }, "Unexpected recovery-test Pocket ID SSM mappings")
    route = one(pocket, "HTTPRoute", "pocket-id")
    require(route["spec"]["hostnames"] == ["auth.kurza.click"]
            and route["spec"]["parentRefs"][0]["sectionName"] == "kurza-click-https"
            and route["metadata"]["labels"].get("infrastructure.kurza.click/public-dns") == "true",
            "Unexpected recovery-test Pocket ID HTTPRoute")

    probe = children(apps, "rehearsal-probe")
    probe_route = one(probe, "HTTPRoute", "rehearsal-probe")
    require(probe_route["spec"]["hostnames"] == ["test.kurza.click"]
            and probe_route["spec"]["parentRefs"][0]["sectionName"] == "kurza-click-https"
            and probe_route["metadata"]["labels"].get("infrastructure.kurza.click/public-dns") == "true",
            "Unexpected recovery-test probe HTTPRoute")
    one(probe, "NetworkPolicy", "rehearsal-probe-ingress")

    ingress = children(apps, "public-ingress")
    listeners = {item["name"]: item for item in one(ingress, "Gateway", "public")["spec"]["listeners"]}
    require(set(listeners) == {"http", "kurza-click-root-https", "kurza-click-https"},
            f"Unexpected recovery-test Gateway listeners: {sorted(listeners)}")
    token = mappings(ingress, "external-dns", "cloudflare-api-token")
    require(token == {"api-token": "/kurza-recovery-test/networking/cloudflare-external-dns-token"},
            "Unexpected recovery-test ExternalDNS token parameter")

    eso_store = children(apps, "external-secrets-store")
    store = one(eso_store, "ClusterSecretStore", "aws-ssm")
    require(set(store["spec"]["conditions"][0]["namespaces"]) == {"tailscale", "external-dns", "pocket-id", "cert-manager"},
            "recovery-test ClusterSecretStore must allowlist only the 4 single-zone namespaces")

    ts_platform = children(apps, "tailscale-operator")
    oauth = mappings(ts_platform, "tailscale", "operator-oauth")
    require(all(v.startswith("/kurza-recovery-test/networking/") for v in oauth.values()),
            "recovery-test Tailscale OAuth must use /kurza-recovery-test/networking/")
    proxy_group = one(ts_platform, "ProxyGroup", "argocd-rebuild-ingress")
    require(proxy_group["spec"]["tags"] == ["tag:kurza-test-k8s-proxy"], "Unexpected recovery-test ProxyGroup tag")
    ts_ing = one(ts_platform, "Ingress", "argocd-rebuild")
    require(ts_ing["metadata"]["annotations"]["tailscale.com/proxy-group"] == "argocd-rebuild-ingress"
            and ts_ing["metadata"]["annotations"]["tailscale.com/tags"] == "tag:kurza-test-argocd"
            and ts_ing["spec"]["tls"][0]["hosts"] == ["argocd-rebuild"],
            "Unexpected recovery-test Tailscale Ingress")

    for objects in (root, apps, policies, pocket, probe, ingress, eso_store, ts_platform):
        check_daemonset_hostport_rollout(objects)
    rendered_text = yaml.safe_dump_all([
        *apps, *policies, *pocket, *probe, *ingress, *eso_store, *ts_platform
    ])
    for forbidden in (
        "kurza.nl",
        "dylannas.nl",
        "melanievandegraaf.nl",
        "/kurza-infrastructure",
        "tag:kurza-cluster",
        "tag:kurza-k8s-proxy",
        "tag:kurza-argocd",
        "kurza-k8s-operator",
        "showcase-portfolio",
        "declarative-machine-config",
        "init.kurza.nl",
        "external-dns-melanie",
    ):
        # Allow mail@kurza.nl notification email only (not routed DNS domains).
        scrubbed = rendered_text.replace("mail@kurza.nl", "")
        require(forbidden not in scrubbed, f"Production identifier '{forbidden}' leaked into recovery-test manifests")
    require(outputs["argocd_url"]["value"] == "https://argocd-rebuild.test.ts.net", "Unexpected recovery-test argocd_url")


def main():
    check_chart_layout()
    check_gateway_api_kustomization()
    check_root_application_finalizers()
    states = bootstrap_state(run_name=None)
    releases, outputs = states["fresh_credentials"]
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
    for app in apps:
        if app["kind"] == "Application" and ARGOCD_RESOURCES_FINALIZER not in app["metadata"].get("finalizers", []):
            require(
                app["metadata"]["name"] in cleanup_bootstrap.NON_FINALIZED_APPLICATIONS,
                f"Rendered Application {app['metadata']['name']} omits {ARGOCD_RESOURCES_FINALIZER} "
                "without an entry in cleanup_bootstrap.NON_FINALIZED_APPLICATIONS",
            )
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
    dmc_init = children(apps, "declarative-machine-config")
    check_dmc_init(dmc_init)
    ingress = children(apps, "public-ingress")
    check_ingress(ingress)
    for listener in one(ingress, "Gateway", "public")["spec"]["listeners"]:
        require(listener["port"] == {"HTTP": 8000, "HTTPS": 8443}[listener["protocol"]],
                "Gateway listener must match the Traefik entrypoint")
    ts_platform = children(apps, "tailscale-operator")
    eso_store = children(apps, "external-secrets-store")
    rendered = render_charts(apps)
    require(not any(a["kind"] == "Application" and a["metadata"]["name"] == "bitwarden-operator" for a in apps),
            "Bitwarden operator Application must be retired")
    check_external_secrets(apps, rendered["external-secrets"], eso_store)
    check_tailscale_operator(apps, rendered["tailscale-operator"], ts_platform)
    for objects in (argo, root, apps, policies, pocket, dmc_init, ingress, ts_platform, eso_store, *rendered.values()):
        check_daemonset_hostport_rollout(objects)
    check_traefik(rendered["traefik"])
    check_argocd_self_managed(apps, rendered["argocd"], outputs["argocd_url"]["value"])
    check_legacy_migration(outputs["argocd_url"]["value"])
    test_releases, test_outputs = states["recovery_test_profile"]
    check_recovery_test(test_releases, test_outputs)


if __name__ == "__main__":
    main()
