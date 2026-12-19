# Only UUIDs and Secret references enter this release. The Bitwarden operator
# fetches the credential values directly and owns the resulting operator-oauth.
resource "helm_release" "tailscale_credentials" {
  name      = "tailscale-credentials"
  namespace = var.namespace
  chart     = "${path.module}/charts/tailscale-credentials"
  atomic    = true
  timeout   = 600

  values = [yamlencode({
    organizationId = var.bitwarden_organization_id
    clientId       = var.oauth_secret_ids.client_id
    clientSecret   = var.oauth_secret_ids.client_secret
    authSecretName = var.auth_secret_name
  })]
}

resource "helm_release" "tailscale_operator" {
  name       = "tailscale-operator"
  namespace  = var.namespace
  repository = "https://pkgs.tailscale.com/helmcharts"
  chart      = "tailscale-operator"
  version    = var.chart_version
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
      hostname    = var.operator_hostname
      defaultTags = var.operator_tags
    }
    proxyConfig = {
      defaultTags = var.proxy_default_tags
    }
    apiServerProxyConfig = {
      mode = "false"
    }
  })]

  # Readiness waits for Bitwarden to populate the mounted Secret on first boot.
  depends_on = [helm_release.tailscale_credentials]
}
