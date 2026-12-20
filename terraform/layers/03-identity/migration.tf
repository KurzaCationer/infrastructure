# Temporary migration block for PR 2 cutover. Remove this file in PR 3.

removed {
  from = bitwarden-secrets_secret.argocd_client

  lifecycle {
    destroy = false
  }
}
