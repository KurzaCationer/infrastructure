data "terraform_remote_state" "cluster" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    region = var.aws_region
    key    = "cluster/terraform.tfstate"
  }
}

data "terraform_remote_state" "bootstrap" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    region = var.aws_region
    key    = "bootstrap/terraform.tfstate"
  }
}

locals {
  kubeconfig = yamldecode(data.terraform_remote_state.cluster.outputs.kubeconfig)
  cluster    = local.kubeconfig.clusters[0].cluster
  user       = local.kubeconfig.users[0].user
  pocket_id  = data.terraform_remote_state.bootstrap.outputs.pocket_id
  argocd_url = data.terraform_remote_state.bootstrap.outputs.argocd_url
}

provider "bitwarden-secrets" {}

data "bitwarden-secrets_secret" "pocket_id_api" {
  id = local.pocket_id.api_key_secret_id
}

provider "pocketid" {
  base_url  = local.pocket_id.url
  api_token = data.bitwarden-secrets_secret.pocket_id_api.value
}

provider "kubernetes" {
  host                   = local.cluster.server
  cluster_ca_certificate = base64decode(local.cluster["certificate-authority-data"])
  client_certificate     = base64decode(local.user["client-certificate-data"])
  client_key             = base64decode(local.user["client-key-data"])
}
