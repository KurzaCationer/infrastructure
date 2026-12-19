resource "helm_release" "bitwarden_operator" {
  name             = "sm-operator"
  namespace        = "sm-operator-system"
  create_namespace = true
  repository       = "https://charts.bitwarden.com"
  chart            = "sm-operator"
  version          = "2.0.3"
  atomic           = true
  timeout          = 600

  values = [yamlencode({
    settings = {
      cloudRegion           = ""
      bwApiUrlOverride      = var.bitwarden_api_url
      bwIdentityUrlOverride = var.bitwarden_identity_url
    }
  })]
}

# Only UUIDs and Secret references enter this release. The Bitwarden operator
# fetches the credential values directly and owns the resulting operator-oauth.
resource "helm_release" "tailscale_credentials" {
  name      = "tailscale-credentials"
  namespace = kubernetes_namespace_v1.platform["tailscale"].metadata[0].name
  chart     = "${path.module}/charts/tailscale-credentials"
  atomic    = true
  timeout   = 600

  values = [yamlencode({
    organizationId = var.bitwarden_organization_id
    clientId       = var.tailscale_operator_secret_ids.client_id
    clientSecret   = var.tailscale_operator_secret_ids.client_secret
  })]

  depends_on = [helm_release.bitwarden_operator, kubernetes_secret_v1.bitwarden_auth]
}

resource "helm_release" "tailscale_operator" {
  name       = "tailscale-operator"
  namespace  = kubernetes_namespace_v1.platform["tailscale"].metadata[0].name
  repository = "https://pkgs.tailscale.com/helmcharts"
  chart      = "tailscale-operator"
  version    = "1.106.6"
  atomic     = true
  timeout    = 600

  values = [yamlencode({
    # The chart must not create the OAuth Secret or receive credential values.
    oauthSecretVolume = {
      secret = {
        secretName = "operator-oauth"
      }
    }
    operatorConfig = {
      hostname    = "kurza-k8s-operator"
      defaultTags = ["tag:kurza-k8s-operator"]
    }
    proxyConfig = {
      defaultTags = "tag:kurza-k8s-proxy"
    }
    apiServerProxyConfig = {
      mode = "false"
    }
  })]

  # Readiness waits for Bitwarden to populate the mounted Secret on first boot.
  depends_on = [helm_release.tailscale_credentials]
}
