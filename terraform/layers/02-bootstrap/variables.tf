locals {
  magicdns_domain_pattern = "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.ts\\.net$"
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
  description = "AWS region of the existing state bucket and SSM parameters."
  type        = string

  validation {
    condition     = var.aws_region != null && trimspace(var.aws_region) != ""
    error_message = "Provide a non-empty AWS region."
  }
}

variable "parameter_prefix" {
  description = "Root path prefix for SSM Parameter Store entries."
  type        = string
  default     = "/kurza-infrastructure"

  validation {
    condition     = var.parameter_prefix != null && can(regex("^/[a-zA-Z0-9_.-]+$", var.parameter_prefix))
    error_message = "parameter_prefix must be a single leading-slash segment without a trailing slash."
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

variable "eso_aws_access_key_id" {
  description = "Access key ID for External Secrets Operator IAM user; never saved in plans or state."
  type        = string
  sensitive   = true
  ephemeral   = true

  validation {
    condition     = var.eso_aws_access_key_id != null && trimspace(var.eso_aws_access_key_id) != ""
    error_message = "Provide the ESO AWS access key ID."
  }
}

variable "eso_aws_secret_access_key" {
  description = "Secret access key for External Secrets Operator IAM user; never saved in plans or state."
  type        = string
  sensitive   = true
  ephemeral   = true

  validation {
    condition     = var.eso_aws_secret_access_key != null && trimspace(var.eso_aws_secret_access_key) != ""
    error_message = "Provide the ESO AWS secret access key."
  }
}

variable "eso_aws_credentials_revision" {
  description = "Increment when rotating the write-only ESO AWS credentials."
  type        = number
  default     = 1

  validation {
    condition     = var.eso_aws_credentials_revision != null && var.eso_aws_credentials_revision >= 1 && floor(var.eso_aws_credentials_revision) == var.eso_aws_credentials_revision
    error_message = "The credentials revision must be a positive integer."
  }
}

# Kept temporarily during PR 2 dual-run; removed in PR 3.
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
