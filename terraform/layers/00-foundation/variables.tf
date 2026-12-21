variable "aws_region" {
  description = "AWS region hosting state, backups, and SSM parameters."
  type        = string
  default     = "eu-central-1"
}

variable "account_id" {
  description = "AWS account ID owning the foundation resources."
  type        = string
  default     = "154009488279"

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account ID."
  }
}

variable "backup_bucket_name" {
  description = "S3 bucket name for encrypted Pocket ID backups."
  type        = string
  default     = "kurza-infrastructure-backups"
}

variable "state_bucket_name" {
  description = "S3 bucket name for Terraform remote state."
  type        = string
  default     = "kurza-infrastructure-tf-state"
}

variable "github_actions_role_name" {
  description = "Existing manually managed IAM role assumed by GitHub Actions OIDC."
  type        = string
  default     = "kurza-infrastructure-github-actions-role"
}

variable "eso_reader_user_name" {
  description = "IAM user name used by External Secrets Operator to read scoped SSM parameters."
  type        = string
  default     = "kurza-infrastructure-eso-reader"
}

variable "parameter_prefix" {
  description = "Root path prefix for SSM Parameter Store entries."
  type        = string
  default     = "/kurza-infrastructure"

  validation {
    condition     = can(regex("^/[a-zA-Z0-9_.-]+$", var.parameter_prefix))
    error_message = "parameter_prefix must be a single leading-slash segment without a trailing slash."
  }
}

variable "name_prefix" {
  description = "Name prefix for IAM policies managed by this foundation layer."
  type        = string
  default     = "kurza-infrastructure"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be a valid lowercase hyphenated prefix."
  }
}
