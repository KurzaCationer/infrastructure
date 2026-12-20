# Temporary migration blocks for PR 2 cutover. Remove this file in PR 3.

removed {
  from = bitwarden-secrets_secret.pocket_id_encryption

  lifecycle {
    destroy = false
  }
}

removed {
  from = bitwarden-secrets_secret.pocket_id_api

  lifecycle {
    destroy = false
  }
}
