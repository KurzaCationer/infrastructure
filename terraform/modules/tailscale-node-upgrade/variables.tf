variable "nodes" {
  description = "Map of node key to its stable provider ID and MagicDNS hostname."
  type = map(object({
    id   = string
    host = string
  }))

  validation {
    condition = var.nodes != null && alltrue([
      for node in values(var.nodes) :
      node != null &&
      node.id != null && trimspace(node.id) != "" &&
      node.host != null && trimspace(node.host) != ""
    ])
    error_message = "Each node must have a non-empty ID and hostname."
  }
}

variable "tailscale_version" {
  description = "Exact Tailscale version to enforce on each node."
  type        = string

  validation {
    condition     = var.tailscale_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.tailscale_version))
    error_message = "Provide an exact Tailscale semver version, for example 1.106.6."
  }
}

variable "ssh_private_key" {
  description = "SSH private key used to connect to each node over Tailscale."
  type        = string
  sensitive   = true

  validation {
    condition     = var.ssh_private_key != null && trimspace(var.ssh_private_key) != ""
    error_message = "Provide a non-empty SSH private key."
  }
}

variable "ssh_user" {
  description = "SSH user used to execute the daemon upgrade."
  type        = string
  default     = "root"

  validation {
    condition     = var.ssh_user != null && trimspace(var.ssh_user) != ""
    error_message = "Provide a non-empty SSH user."
  }
}

variable "ssh_timeout" {
  description = "SSH connection timeout for upgrade and verification steps."
  type        = string
  default     = "5m"

  validation {
    condition     = var.ssh_timeout != null && can(regex("^[0-9]+[smh]$", var.ssh_timeout))
    error_message = "Provide an SSH timeout duration such as 5m or 120s."
  }
}
