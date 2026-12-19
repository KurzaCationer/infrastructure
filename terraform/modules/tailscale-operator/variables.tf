locals {
  uuid_pattern = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
}

variable "namespace" {
  description = "Existing Kubernetes namespace where the Tailscale operator and its BitwardenSecret run."
  type        = string
  default     = "tailscale"

  validation {
    condition     = var.namespace != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.namespace))
    error_message = "Provide a valid Kubernetes namespace name."
  }
}

variable "chart_version" {
  description = "Pinned tailscale-operator Helm chart version."
  type        = string
  default     = "1.106.6"

  validation {
    condition     = var.chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.chart_version))
    error_message = "Provide an exact semver chart version."
  }
}

variable "bitwarden_organization_id" {
  description = "Bitwarden organization UUID used by the BitwardenSecret mapping."
  type        = string

  validation {
    condition     = var.bitwarden_organization_id != null && can(regex(local.uuid_pattern, var.bitwarden_organization_id))
    error_message = "Provide the Bitwarden organization UUID."
  }
}

variable "oauth_secret_ids" {
  description = "Bitwarden secret UUIDs for the Tailscale operator OAuth client ID and secret; never their values."
  type = object({
    client_id     = string
    client_secret = string
  })

  validation {
    condition = var.oauth_secret_ids == null ? false : alltrue([
      for id in values(var.oauth_secret_ids) : id != null && can(regex(local.uuid_pattern, id))
    ])
    # Report only field names, even if a credential was pasted instead of its UUID.
    error_message = var.oauth_secret_ids == null ? "Provide Bitwarden secret UUIDs for the Tailscale operator OAuth client." : format(
      "Provide Bitwarden secret UUIDs for %s.",
      join(", ", [for name, id in var.oauth_secret_ids : name if !(id != null && can(regex(local.uuid_pattern, id)))])
    )
  }
}

variable "auth_secret_name" {
  description = "Existing Secret containing the Bitwarden operator token key."
  type        = string
  default     = "bitwarden-auth"

  validation {
    condition     = var.auth_secret_name != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.auth_secret_name))
    error_message = "Provide a valid Kubernetes Secret name."
  }
}

variable "operator_hostname" {
  description = "Tailnet hostname for the Kubernetes operator."
  type        = string
  default     = "kurza-k8s-operator"

  validation {
    condition     = var.operator_hostname != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.operator_hostname))
    error_message = "Provide a valid DNS-label hostname for the operator."
  }
}

variable "operator_tags" {
  description = "Default Tailscale ACL tags applied to the operator device."
  type        = list(string)
  default     = ["tag:kurza-k8s-operator"]

  validation {
    condition = var.operator_tags != null && length(var.operator_tags) > 0 && alltrue([
      for tag in var.operator_tags : tag != null && startswith(tag, "tag:")
    ])
    error_message = "Provide at least one Tailscale tag starting with tag:."
  }
}

variable "proxy_default_tags" {
  description = "Default Tailscale ACL tags applied to operator-managed proxies."
  type        = string
  default     = "tag:kurza-k8s-proxy"

  validation {
    condition     = var.proxy_default_tags != null && startswith(var.proxy_default_tags, "tag:")
    error_message = "Provide a Tailscale tag string starting with tag:."
  }
}
