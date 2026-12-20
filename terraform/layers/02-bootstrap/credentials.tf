# Only namespace names and opt-in labels belong here. cert-manager is owned by kube-hetzner.
resource "kubernetes_namespace_v1" "platform" {
  for_each = local.platform_namespaces

  metadata {
    name   = each.key
    labels = each.value
  }
}

resource "kubernetes_namespace_v1" "pocket_id" {
  metadata {
    name = "pocket-id"
    labels = {
      "infrastructure.kurza.nl/public-ingress" = "true"
    }
  }
}

resource "kubernetes_namespace_v1" "external_secrets" {
  metadata {
    name = "external-secrets"
  }
}

resource "kubernetes_secret_v1" "aws_ssm_auth" {
  metadata {
    name      = "aws-ssm-auth"
    namespace = kubernetes_namespace_v1.external_secrets.metadata[0].name
  }
  data_wo = {
    "access-key-id"     = var.eso_aws_access_key_id
    "secret-access-key" = var.eso_aws_secret_access_key
  }
  data_wo_revision = var.eso_aws_credentials_revision
  type             = "Opaque"
}

# Kept temporarily during PR 2 dual-run for fast rollback; removed in PR 3.
resource "kubernetes_secret_v1" "bitwarden_auth" {
  for_each = {
    tailscale            = kubernetes_namespace_v1.platform["tailscale"].metadata[0].name
    external-dns         = kubernetes_namespace_v1.platform["external-dns"].metadata[0].name
    external-dns-melanie = kubernetes_namespace_v1.platform["external-dns-melanie"].metadata[0].name
    pocket-id            = kubernetes_namespace_v1.pocket_id.metadata[0].name
    cert-manager         = "cert-manager"
  }

  metadata {
    name      = "bitwarden-auth"
    namespace = each.value
  }
  data_wo          = { token = var.bitwarden_operator_access_token }
  data_wo_revision = var.bitwarden_operator_access_token_revision
  type             = "Opaque"
}

resource "random_password" "pocket_id_encryption" {
  length  = 64
  special = false
}

resource "aws_ssm_parameter" "pocket_id_encryption" {
  name      = "${var.parameter_prefix}/identity/pocket-id-encryption-key"
  type      = "SecureString"
  tier      = "Standard"
  value     = random_password.pocket_id_encryption.result
  overwrite = true

  # Preserves the live key across cutover and prevents Deploy from reverting a
  # restored encryption key after restore-pocket-id.py refreshes state.
  lifecycle {
    ignore_changes = [value]
  }
}

resource "random_password" "pocket_id_api" {
  length  = 64
  special = false
}

resource "aws_ssm_parameter" "pocket_id_api" {
  name      = "${var.parameter_prefix}/identity/pocket-id-provisioning-api-key"
  type      = "SecureString"
  tier      = "Standard"
  value     = random_password.pocket_id_api.result
  overwrite = true

  lifecycle {
    ignore_changes = [value]
  }
}
