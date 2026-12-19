# Drop Terraform ownership of previously bootstrapped Helm releases without
# uninstalling them; Argo CD now manages Traefik, Bitwarden, and Tailscale.
removed {
  from = module.traefik.helm_release.traefik

  lifecycle {
    destroy = false
  }
}

removed {
  from = module.bitwarden_operator.helm_release.bitwarden_operator

  lifecycle {
    destroy = false
  }
}

removed {
  from = module.tailscale_operator.helm_release.tailscale_credentials

  lifecycle {
    destroy = false
  }
}

removed {
  from = module.tailscale_operator.helm_release.tailscale_operator

  lifecycle {
    destroy = false
  }
}

module "argocd" {
  source = "../../modules/argocd"

  url                   = local.argocd_url
  admin_group           = local.argocd_admin_group
  root_application_name = local.root_application_name
}

# Helm must discover the Application CRD after Argo CD has installed it.
# Explicit dependencies ensure GitOps apps start after and destroy before
# the Bitwarden auth Secrets and managed namespaces.
resource "helm_release" "argocd_root" {
  name      = "argocd-root"
  namespace = module.argocd.namespace
  chart     = "${path.module}/charts/argocd-root"
  atomic    = true
  timeout   = 600

  values = [yamlencode({
    name                          = local.root_application_name
    pocketHost                    = local.pocket_host
    organizationId                = var.bitwarden_organization_id
    bitwardenApiUrl               = var.bitwarden_api_url
    bitwardenIdentityUrl          = var.bitwarden_identity_url
    tailscaleClientIdSecretId     = var.tailscale_operator_secret_ids.client_id
    tailscaleClientSecretSecretId = var.tailscale_operator_secret_ids.client_secret
    publicIPv4                    = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
    encryptionKeySecretId         = bitwarden-secrets_secret.pocket_id_encryption.id
    apiKeySecretId                = bitwarden-secrets_secret.pocket_id_api.id
    argocdUrl                     = local.argocd_url
    argocdAdminGroup              = local.argocd_admin_group
  })]

  lifecycle {
    precondition {
      condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$", local.pocket_host))
      error_message = "argocd/pocket-host.txt must contain a valid bare hostname without scheme or path."
    }
  }

  depends_on = [
    kubernetes_namespace_v1.platform,
    kubernetes_namespace_v1.pocket_id,
    kubernetes_secret_v1.bitwarden_auth,
  ]
}
