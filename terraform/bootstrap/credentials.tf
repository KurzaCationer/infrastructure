# Only namespace names and opt-in labels belong here. cert-manager is owned by kube-hetzner.
resource "kubernetes_namespace_v1" "platform" {
  for_each = {
    tailscale            = {}
    external-dns         = {}
    external-dns-melanie = {}
    showcase-portfolio   = { "infrastructure.melanievandegraaf.nl/public-ingress" = "true" }
  }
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

resource "bitwarden-secrets_secret" "pocket_id_encryption" {
  key        = "pocket-id-encryption-key"
  project_id = var.bitwarden_identity_project_id
  length     = 64
  special    = false
}

resource "bitwarden-secrets_secret" "pocket_id_api" {
  key        = "pocket-id-provisioning-api-key"
  project_id = var.bitwarden_identity_project_id
  length     = 64
  special    = false
}
