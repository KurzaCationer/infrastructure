provider "bitwarden-secrets" {}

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
