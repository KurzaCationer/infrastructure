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
