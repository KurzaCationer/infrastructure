output "namespace" {
  description = "Namespace where the Tailscale operator runs."
  value       = helm_release.tailscale_operator.namespace
}

output "release_name" {
  description = "Helm release name of the Tailscale operator."
  value       = helm_release.tailscale_operator.name
}

output "proxy_default_tags" {
  description = "Default Tailscale tag applied to operator-managed proxies."
  value       = var.proxy_default_tags
}
