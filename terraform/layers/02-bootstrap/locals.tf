locals {
  profile_data               = jsondecode(file("${path.module}/../../../environments/${var.profile}.json"))
  effective_parameter_prefix = coalesce(var.parameter_prefix, local.profile_data.parameterPrefix)
  effective_target_revision  = coalesce(var.target_revision, local.profile_data.targetRevision)

  kubeconfig = yamldecode(data.terraform_remote_state.cluster.outputs.kubeconfig)
  cluster    = local.kubeconfig.clusters[0].cluster
  user       = local.kubeconfig.users[0].user

  pocket_host           = var.profile == "production" ? trimspace(file("${path.module}/../../../argocd/charts/pocket-id/pocket-host.txt")) : local.profile_data.pocketHost
  argocd_url            = "https://${local.profile_data.tailscale.serviceHost}.${var.tailscale_magicdns_domain}"
  root_application_name = "infrastructure"

  primary_account         = local.profile_data.accounts["external-dns"]
  primary_zone            = local.primary_account.zones[0]
  primary_namespace_label = local.primary_account.namespaceLabel
  primary_dns_label       = local.primary_account.dnsLabel

  has_melanie_account = contains(keys(local.profile_data.accounts), "external-dns-melanie")
  include_showcase    = contains(local.profile_data.includeApps, "showcase-portfolio")
  include_dmc         = contains(local.profile_data.includeApps, "declarative-machine-config")
  probe_host          = try(local.profile_data.probeHost, null)

  platform_namespaces = merge(
    {
      tailscale    = {}
      external-dns = {}
    },
    local.has_melanie_account ? {
      external-dns-melanie = {}
    } : {},
    local.include_showcase ? {
      showcase-portfolio = { (local.profile_data.accounts["external-dns-melanie"].namespaceLabel) = "true" }
    } : {},
    local.include_dmc ? {
      declarative-machine-config = { (local.primary_namespace_label) = "true" }
    } : {},
    local.probe_host != null ? {
      rehearsal-probe = { (local.primary_namespace_label) = "true" }
    } : {},
  )

  allowed_eso_namespaces = concat(
    ["tailscale"],
    keys(local.profile_data.accounts),
    ["pocket-id", "cert-manager"],
  )
}
