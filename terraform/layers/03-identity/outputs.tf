output "argocd_group_id" {
  description = "Pocket ID group ID authorized as Argo CD administrators."
  value       = pocketid_group.argocd_admins.id
}

output "argocd_client_id" {
  description = "Pocket ID OIDC client ID configured for Argo CD."
  value       = pocketid_client.argocd.id
}

output "argocd_issuer_url" {
  description = "Pocket ID issuer URL configured in argocd-cm."
  value       = local.pocket_id.url
}
