provider "bitwarden-secrets" {}

data "bitwarden-secrets_secret" "hcloud_token" {
  id = var.bitwarden_secret_ids.hcloud_token
}

data "bitwarden-secrets_secret" "ssh_public_key" {
  id = var.bitwarden_secret_ids.ssh_public_key
}

data "bitwarden-secrets_secret" "ssh_private_key" {
  id = var.bitwarden_secret_ids.ssh_private_key
}

provider "hcloud" {
  token = data.bitwarden-secrets_secret.hcloud_token.value
}
