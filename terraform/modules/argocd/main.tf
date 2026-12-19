# Terraform performs the initial bootstrap install and owns the Tailscale
# Ingress, ProxyGroup, and pre-delete cleanup Job via extraObjects. Argo CD
# manages its own chart upgrades and core configuration via GitOps afterward.
resource "helm_release" "argocd" {
  name             = var.release_name
  namespace        = var.namespace
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.chart_version
  atomic           = true
  timeout          = 900

  # extraObjects includes a Tailscale ProxyGroup. Helm creates it only after
  # the caller guarantees operator CRDs exist; Terraform need not discover them
  # during plan. The pre-delete hook waits for root Application, Ingress, and
  # ProxyGroup cleanup before the operator is uninstalled.
  values = [
    templatefile("${path.module}/values/argocd.yaml.tftpl", {
      release_name          = var.release_name
      namespace             = var.namespace
      admin_group           = var.admin_group
      root_application_name = var.root_application_name
      ingress_hostname      = var.ingress_hostname
      proxy_group_name      = var.proxy_group_name
      proxy_group_tags      = var.proxy_group_tags
      ingress_tags          = var.ingress_tags
    }),
    yamlencode({
      configs = {
        cm = {
          url = var.url
        }
      }
    }),
  ]

  # Once bootstrapped, Argo CD self-manages chart version and core config via
  # argocd/templates/argocd.yaml. Ignore drift here so Terraform does not
  # downgrade or revert GitOps-managed updates.
  lifecycle {
    ignore_changes = [version, values]
  }
}
