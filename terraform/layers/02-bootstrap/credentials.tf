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
      (local.primary_namespace_label) = "true"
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

resource "random_password" "pocket_id_encryption" {
  length  = 64
  special = false
}

resource "aws_ssm_parameter" "pocket_id_encryption" {
  name      = "${local.effective_parameter_prefix}/identity/pocket-id-encryption-key"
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
  name      = "${local.effective_parameter_prefix}/identity/pocket-id-provisioning-api-key"
  type      = "SecureString"
  tier      = "Standard"
  value     = random_password.pocket_id_api.result
  overwrite = true

  lifecycle {
    ignore_changes = [value]
  }
}
