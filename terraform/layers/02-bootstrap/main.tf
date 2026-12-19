# Terraform performs the initial Argo CD bootstrap install and owns the
# pre-delete cleanup Job via extraObjects. Argo CD manages its own chart
# upgrades and core configuration via GitOps afterward, sharing the same
# argocd/values/argocd.yaml file.
resource "helm_release" "argocd" {
  name             = "argocd"
  namespace        = "argocd"
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = "10.20.12"
  atomic           = true
  timeout          = 900

  # The pre-delete hook waits for root Application cleanup and then deletes the
  # Tailscale Ingress and ProxyGroup in order while the Tailscale operator and
  # its namespace are still intact.
  values = [
    file("${path.module}/../../../argocd/values/argocd.yaml"),
    templatefile("${path.module}/values/argocd-cleanup.yaml.tftpl", {
      release_name          = "argocd"
      namespace             = "argocd"
      root_application_name = local.root_application_name
      proxy_group_name      = "argocd-ingress"
    }),
    yamlencode({
      configs = {
        cm = {
          url = local.argocd_url
        }
      }
    }),
  ]

  # Keep namespaces and Bitwarden auth Secrets alive during teardown until the
  # pre-delete cleanup Job finishes removing Tailscale resources.
  depends_on = [
    kubernetes_namespace_v1.platform,
    kubernetes_namespace_v1.pocket_id,
    kubernetes_secret_v1.bitwarden_auth,
  ]

  # Once bootstrapped, Argo CD self-manages chart version and core config via
  # argocd/root/templates/argocd.yaml. Ignore drift here so Terraform does not
  # downgrade or revert GitOps-managed updates.
  lifecycle {
    ignore_changes = [version, values]
  }
}

# Helm must discover the Application CRD after Argo CD has installed it.
# Use the official argocd-apps chart so Terraform injects only dynamic outputs
# and private tenant identifiers into the root Application.
resource "helm_release" "argocd_root" {
  name       = "argocd-root"
  namespace  = helm_release.argocd.namespace
  repository = "https://argoproj.github.io/argo-helm"
  chart      = "argocd-apps"
  version    = "2.0.10"
  atomic     = true
  timeout    = 600

  values = [yamlencode({
    applications = {
      (local.root_application_name) = {
        namespace  = helm_release.argocd.namespace
        finalizers = ["resources-finalizer.argocd.argoproj.io"]
        project    = "default"
        destination = {
          server    = "https://kubernetes.default.svc"
          namespace = helm_release.argocd.namespace
        }
        source = {
          repoURL        = "https://github.com/KurzaCationer/infrastructure.git"
          targetRevision = "main"
          path           = "argocd/root"
          helm = {
            valuesObject = {
              organizationId        = var.bitwarden_organization_id
              publicIPv4            = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
              encryptionKeySecretId = bitwarden-secrets_secret.pocket_id_encryption.id
              apiKeySecretId        = bitwarden-secrets_secret.pocket_id_api.id
              argocdUrl             = local.argocd_url
            }
          }
        }
        syncPolicy = {
          automated = {
            prune    = true
            selfHeal = true
          }
          retry = {
            limit = 5
            backoff = {
              duration    = "10s"
              factor      = 2
              maxDuration = "3m"
            }
          }
        }
      }
    }
  })]

  lifecycle {
    precondition {
      condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$", local.pocket_host))
      error_message = "argocd/charts/pocket-id/pocket-host.txt must contain a valid bare hostname without scheme or path."
    }
  }

  depends_on = [
    kubernetes_namespace_v1.platform,
    kubernetes_namespace_v1.pocket_id,
    kubernetes_secret_v1.bitwarden_auth,
  ]
}
