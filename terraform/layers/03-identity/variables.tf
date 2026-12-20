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
