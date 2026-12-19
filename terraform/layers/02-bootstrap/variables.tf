locals {
  uuid_pattern            = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
  magicdns_domain_pattern = "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.ts\\.net$"
  https_url_pattern       = "^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[^\\s]*)?$"
}

variable "state_bucket" {
  description = "Existing S3 bucket containing the cluster and bootstrap states."
  type        = string

  validation {
    condition     = var.state_bucket != null && trimspace(var.state_bucket) != ""
    error_message = "Provide a non-empty S3 state bucket name."
  }
}

variable "aws_region" {
  description = "AWS region of the existing state bucket."
  type        = string

  validation {
    condition     = var.aws_region != null && trimspace(var.aws_region) != ""
    error_message = "Provide a non-empty AWS region for the state bucket."
  }
}

variable "bitwarden_identity_project_id" {
  description = "Existing Bitwarden project UUID for generated identity secrets. Terraform needs write access and the cluster operator needs read access."
  type        = string

  validation {
    condition     = var.bitwarden_identity_project_id != null && can(regex(local.uuid_pattern, var.bitwarden_identity_project_id))
    error_message = "Provide the Bitwarden project UUID for identity secrets."
  }
}

variable "tailscale_magicdns_domain" {
  description = "Tailnet MagicDNS domain, without a trailing dot."
  type        = string

  validation {
    condition     = var.tailscale_magicdns_domain != null && can(regex(local.magicdns_domain_pattern, var.tailscale_magicdns_domain))
    error_message = "Provide the tailnet domain, for example example-tailnet.ts.net."
  }
}

variable "bitwarden_organization_id" {
  description = "Bitwarden organization UUID used by the in-cluster secrets operator."
  type        = string

  validation {
    condition     = var.bitwarden_organization_id != null && can(regex(local.uuid_pattern, var.bitwarden_organization_id))
    error_message = "Provide the Bitwarden organization UUID for the secrets operator."
  }
}

variable "bitwarden_operator_access_token" {
  description = "Bitwarden machine token for the in-cluster operator; never saved in plans or state."
  type        = string
  sensitive   = true
  ephemeral   = true

  validation {
    condition     = var.bitwarden_operator_access_token != null && trimspace(var.bitwarden_operator_access_token) != ""
    error_message = "Provide the Bitwarden operator machine token."
  }
}

variable "bitwarden_operator_access_token_revision" {
  description = "Increment when rotating the write-only Bitwarden operator token."
  type        = number
  default     = 1

  validation {
    condition     = var.bitwarden_operator_access_token_revision != null && var.bitwarden_operator_access_token_revision >= 1 && floor(var.bitwarden_operator_access_token_revision) == var.bitwarden_operator_access_token_revision
    error_message = "The token revision must be a positive integer."
  }
}

variable "bitwarden_api_url" {
  description = "Bitwarden API endpoint (US, EU, or self-hosted)."
  type        = string
  default     = "https://api.bitwarden.com"

  validation {
    condition     = var.bitwarden_api_url != null && can(regex(local.https_url_pattern, var.bitwarden_api_url))
    error_message = "Provide an HTTPS Bitwarden API URL."
  }
}

variable "bitwarden_identity_url" {
  description = "Bitwarden identity endpoint matching the API endpoint."
  type        = string
  default     = "https://identity.bitwarden.com"

  validation {
    condition     = var.bitwarden_identity_url != null && can(regex(local.https_url_pattern, var.bitwarden_identity_url))
    error_message = "Provide an HTTPS Bitwarden identity URL."
  }
}

variable "tailscale_operator_secret_ids" {
  description = "Bitwarden secret UUIDs for the operator OAuth client ID and secret; never their values."
  type = object({
    client_id     = string
    client_secret = string
  })

  validation {
    condition = var.tailscale_operator_secret_ids == null ? false : alltrue([
      for id in values(var.tailscale_operator_secret_ids) : id != null && can(regex(local.uuid_pattern, id))
    ])
    # Report only field names, even if a credential was pasted instead of its UUID.
    error_message = var.tailscale_operator_secret_ids == null ? "Provide Bitwarden UUIDs for both OAuth credential secrets." : format(
      "Provide Bitwarden secret UUIDs for %s.",
      join(", ", [for name, id in var.tailscale_operator_secret_ids : name if !(id != null && can(regex(local.uuid_pattern, id)))])
    )
  }
}
