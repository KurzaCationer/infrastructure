# Drop Terraform ownership of the previously bootstrapped Traefik release
# without uninstalling it; Argo CD now manages Traefik via GitOps.
removed {
  from = module.traefik.helm_release.traefik

  lifecycle {
    destroy = false
  }
}

module "bitwarden_operator" {
  source = "../../modules/bitwarden-operator"

  api_url      = var.bitwarden_api_url
  identity_url = var.bitwarden_identity_url
}

module "tailscale_operator" {
  source = "../../modules/tailscale-operator"

  namespace                 = kubernetes_namespace_v1.platform["tailscale"].metadata[0].name
  bitwarden_organization_id = var.bitwarden_organization_id
  oauth_secret_ids          = var.tailscale_operator_secret_ids

  depends_on = [module.bitwarden_operator, kubernetes_secret_v1.bitwarden_auth]
}

module "argocd" {
  source = "../../modules/argocd"

  url                   = local.argocd_url
  admin_group           = local.argocd_admin_group
  root_application_name = local.root_application_name

  # Wait only for the Tailscale operator CRDs required by ProxyGroup.
  # The Bitwarden-backed workload namespaces are required by argocd_root.
  depends_on = [module.tailscale_operator]
}

# Helm must discover the Application CRD after Argo CD has installed it.
# Explicit dependencies ensure GitOps apps start after and destroy before
# the Bitwarden operator, auth Secrets, and managed namespaces.
resource "helm_release" "argocd_root" {
  name      = "argocd-root"
  namespace = module.argocd.namespace
  chart     = "${path.module}/charts/argocd-root"
  atomic    = true
  timeout   = 600

  values = [yamlencode({
    name                  = local.root_application_name
    pocketHost            = local.pocket_host
    organizationId        = var.bitwarden_organization_id
    publicIPv4            = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
    encryptionKeySecretId = bitwarden-secrets_secret.pocket_id_encryption.id
    apiKeySecretId        = bitwarden-secrets_secret.pocket_id_api.id
    argocdUrl             = local.argocd_url
    argocdAdminGroup      = local.argocd_admin_group
  })]

  lifecycle {
    precondition {
      condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$", local.pocket_host))
      error_message = "argocd/pocket-host.txt must contain a valid bare hostname without scheme or path."
    }
  }

  depends_on = [
    module.bitwarden_operator,
    kubernetes_namespace_v1.platform,
    kubernetes_namespace_v1.pocket_id,
    kubernetes_secret_v1.bitwarden_auth,
  ]
}
