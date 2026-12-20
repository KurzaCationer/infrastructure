# Terraform performs the initial Argo CD bootstrap install. Argo CD manages
# its own chart upgrades and core configuration via GitOps afterward, sharing
# the same argocd/values/argocd.yaml file. Ordered teardown cleanup runs in
# .github/scripts/cleanup_bootstrap.py before bootstrap is destroyed.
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
    file("${path.module}/../../../argocd/values/argocd.yaml"),
    yamlencode({
      configs = {
        cm = {
          url = local.argocd_url
        }
      }
    }),
  ]

  # Keep namespaces and ESO auth Secret alive during teardown until
  # cleanup_bootstrap.py finishes removing GitOps and Tailscale resources.
  depends_on = [
    kubernetes_namespace_v1.platform,
    kubernetes_namespace_v1.pocket_id,
    kubernetes_namespace_v1.external_secrets,
    kubernetes_secret_v1.aws_ssm_auth,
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
          repoURL        = local.profile_data.repoUrl
          targetRevision = local.effective_target_revision
          path           = "argocd/root"
          helm = {
            valuesObject = {
              publicIPv4                 = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
              encryptionKeyParameterName = aws_ssm_parameter.pocket_id_encryption.name
              apiKeyParameterName        = aws_ssm_parameter.pocket_id_api.name
              argocdUrl                  = local.argocd_url
              repoUrl                    = local.profile_data.repoUrl
              targetRevision             = local.effective_target_revision
              awsRegion                  = var.aws_region
              parameterPrefix            = local.effective_parameter_prefix
              singleZone                 = local.profile_data.singleZone
              pocketHost                 = local.pocket_host
              pocketSectionName          = local.primary_zone.wildcard
              pocketDnsLabel             = local.primary_dns_label
              probeHost                  = local.probe_host != null ? local.probe_host : ""
              probeSectionName           = local.probe_host != null ? local.primary_zone.wildcard : ""
              probeDnsLabel              = local.probe_host != null ? local.primary_dns_label : ""
              acmeEmail                  = local.profile_data.acmeEmail
              accounts                   = local.profile_data.accounts
              includeApps                = local.profile_data.includeApps
              tailscale                  = local.profile_data.tailscale
              allowedNamespaces          = local.allowed_eso_namespaces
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
    kubernetes_namespace_v1.external_secrets,
    kubernetes_secret_v1.aws_ssm_auth,
  ]
}
