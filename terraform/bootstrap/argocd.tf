resource "helm_release" "argocd" {
  name             = "argocd"
  namespace        = "argocd"
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = "10.20.12"
  atomic           = true
  timeout          = 900

  values = [
    file("${path.module}/values/argocd.yaml"),
    yamlencode({
      configs = {
        cm = {
          url = local.argocd_url
        }
      }
    }),
  ]

  # extraObjects includes a ProxyGroup. Helm creates it only after the operator
  # has installed its CRDs; Terraform need not discover those CRDs during plan.
  # The Argo CD pre-delete hook waits for Ingress and ProxyGroup
  # cleanup before this dependency allows the operator to be uninstalled.
  depends_on = [helm_release.tailscale_operator, helm_release.traefik, kubernetes_namespace_v1.platform]
}

# Helm must discover the Application CRD after Argo CD has installed it.
resource "helm_release" "argocd_root" {
  name      = "argocd-root"
  namespace = helm_release.argocd.namespace
  chart     = "${path.module}/charts/argocd-root"
  atomic    = true
  timeout   = 600

  values = [yamlencode({
    pocketHost            = local.pocket_host
    organizationId        = var.bitwarden_organization_id
    publicIPv4            = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
    encryptionKeySecretId = bitwarden-secrets_secret.pocket_id_encryption.id
    apiKeySecretId        = bitwarden-secrets_secret.pocket_id_api.id
  })]
}
