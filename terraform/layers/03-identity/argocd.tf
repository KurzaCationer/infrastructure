locals {
  profile_data               = jsondecode(file("${path.module}/../../../environments/${var.profile}.json"))
  effective_parameter_prefix = coalesce(var.parameter_prefix, local.profile_data.parameterPrefix)
}

resource "pocketid_group" "argocd_admins" {
  name          = local.profile_data.pocketId.adminGroupName
  friendly_name = local.profile_data.pocketId.adminGroupFriendlyName
}

resource "pocketid_client" "argocd" {
  name                = local.profile_data.pocketId.oidcClientName
  client_id           = local.profile_data.pocketId.oidcClientId
  callback_urls       = ["${local.argocd_url}/auth/callback"]
  launch_url          = local.argocd_url
  is_public           = false
  pkce_enabled        = true
  is_group_restricted = true
  allowed_user_groups = [pocketid_group.argocd_admins.id]
  generate_secret     = true

  lifecycle {
    precondition {
      condition     = startswith(local.argocd_url, "https://") && startswith(local.pocket_id.url, "https://")
      error_message = "Argo CD and Pocket ID URLs from bootstrap state must use HTTPS."
    }
  }
}

resource "aws_ssm_parameter" "argocd_client" {
  name      = "${local.effective_parameter_prefix}/identity/argocd-pocket-id-client-secret"
  type      = "SecureString"
  tier      = "Standard"
  value     = pocketid_client.argocd.client_secret
  overwrite = true

  lifecycle {
    ignore_changes = [value]
  }
}

# The value is already sensitive state in Pocket ID and SSM resources.
# Terraform owns this Secret; External Secrets Operator does not reconcile it.
resource "kubernetes_secret_v1" "argocd_oidc" {
  metadata {
    name      = "argocd-pocket-id"
    namespace = "argocd"
    labels    = { "app.kubernetes.io/part-of" = "argocd" }
  }
  data = {
    client-secret = aws_ssm_parameter.argocd_client.value
  }
}

# Own only this additional data key. Helm continues to manage the ConfigMap's
# other fields and must not declare oidc.config in its values.
resource "kubernetes_config_map_v1_data" "argocd_oidc" {
  metadata {
    name      = "argocd-cm"
    namespace = "argocd"
  }
  field_manager = "terraform-identity"
  data = {
    "oidc.config" = yamlencode({
      name                     = "Pocket ID"
      issuer                   = local.pocket_id.url
      clientID                 = pocketid_client.argocd.id
      clientSecret             = "$argocd-pocket-id:client-secret"
      requestedScopes          = ["openid", "profile", "email", "groups"]
      requestedIDTokenClaims   = { groups = { essential = true } }
      enablePKCEAuthentication = true
    })
  }
  depends_on = [kubernetes_secret_v1.argocd_oidc]
}
