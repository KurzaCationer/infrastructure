provider "bitwarden-secrets" {}

provider "hcloud" {
  token = data.bitwarden-secrets_secret.hcloud_token.value
}
