output "node_keys" {
  description = "Node keys tracked for Tailscale daemon upgrades."
  value       = sort(keys(terraform_data.tailscale_version))
}

output "script_sha256" {
  description = "SHA-256 digest of the normalized upgrade script."
  value       = local.tailscale_update_sha256
}

output "tailscale_version" {
  description = "Target Tailscale version enforced on the nodes."
  value       = var.tailscale_version
}
