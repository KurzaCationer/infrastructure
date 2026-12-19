resource "helm_release" "bitwarden_operator" {
  name             = var.release_name
  namespace        = var.namespace
  create_namespace = true
  repository       = "https://charts.bitwarden.com"
  chart            = "sm-operator"
  version          = var.chart_version
  atomic           = true
  timeout          = 600

  values = [yamlencode({
    settings = {
      cloudRegion           = ""
      bwApiUrlOverride      = var.api_url
      bwIdentityUrlOverride = var.identity_url
    }
  })]
}
