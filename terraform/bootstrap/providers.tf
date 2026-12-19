data "terraform_remote_state" "cluster" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    region = var.aws_region
    key    = "cluster/terraform.tfstate"
  }
}

locals {
  kubeconfig  = yamldecode(data.terraform_remote_state.cluster.outputs.kubeconfig)
  cluster     = local.kubeconfig.clusters[0].cluster
  user        = local.kubeconfig.users[0].user
  pocket_host = trimspace(file("${path.module}/../../argocd/pocket-host.txt"))
  argocd_url  = "https://argocd.${var.tailscale_magicdns_domain}"
}

provider "kubernetes" {
  host                   = local.cluster.server
  cluster_ca_certificate = base64decode(local.cluster["certificate-authority-data"])
  client_certificate     = base64decode(local.user["client-certificate-data"])
  client_key             = base64decode(local.user["client-key-data"])
}

provider "helm" {
  kubernetes = {
    host                   = local.cluster.server
    cluster_ca_certificate = base64decode(local.cluster["certificate-authority-data"])
    client_certificate     = base64decode(local.user["client-certificate-data"])
    client_key             = base64decode(local.user["client-key-data"])
  }
}


provider "bitwarden-secrets" {}
