output "namespace" {
  description = "Namespace where Traefik runs."
  value       = helm_release.traefik.namespace
}

output "release_name" {
  description = "Helm release name of Traefik."
  value       = helm_release.traefik.name
}
