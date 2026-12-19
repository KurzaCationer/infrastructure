output "namespace" {
  description = "Namespace where Argo CD runs."
  value       = helm_release.argocd.namespace
}

output "release_name" {
  description = "Helm release name of Argo CD."
  value       = helm_release.argocd.name
}

output "url" {
  description = "External HTTPS URL configured for Argo CD."
  value       = var.url
}

output "admin_group" {
  description = "OIDC group name granted administrator RBAC in Argo CD."
  value       = var.admin_group
}
