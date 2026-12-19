output "namespace" {
  description = "Namespace where the Bitwarden Secrets Manager operator runs."
  value       = helm_release.bitwarden_operator.namespace
}

output "release_name" {
  description = "Helm release name of the Bitwarden Secrets Manager operator."
  value       = helm_release.bitwarden_operator.name
}
