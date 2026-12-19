# Terraform performs the initial bootstrap install and owns the pre-delete
# cleanup Job via extraObjects. Argo CD manages its own chart upgrades and
# core configuration via GitOps afterward, and tailscale-operator manages
# Argo CD's Tailscale ProxyGroup and Ingress.
resource "helm_release" "argocd" {
  name             = var.release_name
  namespace        = var.namespace
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.chart_version
  atomic           = true
  timeout          = 900

  # The pre-delete hook waits for root Application cleanup and then deletes the
  # Tailscale Ingress and ProxyGroup in order while the Tailscale operator is
  # still running.
  values = [
    templatefile("${path.module}/values/argocd.yaml.tftpl", {
      release_name          = var.release_name
      namespace             = var.namespace
      admin_group           = var.admin_group
      root_application_name = var.root_application_name
      proxy_group_name      = var.proxy_group_name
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
