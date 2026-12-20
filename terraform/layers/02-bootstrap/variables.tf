locals {
  magicdns_domain_pattern = "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.ts\\.net$"
}

variable "profile" {
  description = "Environment profile name loaded from environments/<profile>.json."
  type        = string
  default     = "production"

  validation {
    condition     = var.profile != null && contains(["production", "test-ephemeral"], var.profile)
    error_message = "profile must be either production or test-ephemeral."
  }
}

variable "allow_test_ephemeral_apply" {
  description = "Must be true only inside GitHub Actions environment recovery-test when profile is test-ephemeral."
  type        = bool
  default     = false

  validation {
    condition     = var.allow_test_ephemeral_apply != null && (var.profile != "test-ephemeral" || var.allow_test_ephemeral_apply)
    error_message = "Applying test-ephemeral requires allow_test_ephemeral_apply = true (CI recovery-test environment only)."
  }
}

variable "target_revision" {
  description = "Git revision pinned on Argo CD Applications (defaults to profile targetRevision; required 40-char SHA for test-ephemeral)."
  type        = string
  default     = null

  validation {
    condition = (
      var.profile == "test-ephemeral"
      ? (var.target_revision != null && can(regex("^[0-9a-f]{40}$", var.target_revision)))
      : (var.target_revision == null || trimspace(var.target_revision) != "")
    )
    error_message = "test-ephemeral requires target_revision pinned to a 40-character commit SHA."
  }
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
  description = "Root path prefix for SSM Parameter Store entries (defaults to the selected profile prefix)."
  type        = string
  default     = null

  validation {
    condition     = var.parameter_prefix == null || can(regex("^/[a-zA-Z0-9_.-]+$", var.parameter_prefix))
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
