locals {
  kubeconfig = yamldecode(data.terraform_remote_state.cluster.outputs.kubeconfig)
  cluster    = local.kubeconfig.clusters[0].cluster
  user       = local.kubeconfig.users[0].user

  pocket_host           = trimspace(file("${path.module}/../../../argocd/pocket-host.txt"))
  argocd_url            = "https://argocd.${var.tailscale_magicdns_domain}"
  argocd_admin_group    = "argocd-admins"
  root_application_name = "infrastructure"

  platform_namespaces = {
    tailscale            = {}
    external-dns         = {}
    external-dns-melanie = {}
    showcase-portfolio   = { "infrastructure.melanievandegraaf.nl/public-ingress" = "true" }
  }
}
