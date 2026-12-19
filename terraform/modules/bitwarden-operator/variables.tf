locals {
  https_url_pattern = "^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[^\\s]*)?$"
}

variable "release_name" {
  description = "Helm release name for the Bitwarden Secrets Manager operator."
  type        = string
  default     = "sm-operator"

  validation {
    condition     = var.release_name != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.release_name))
    error_message = "Provide a valid DNS-label Helm release name."
  }
}

variable "namespace" {
  description = "Kubernetes namespace where the operator is installed."
  type        = string
  default     = "sm-operator-system"

  validation {
    condition     = var.namespace != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.namespace))
    error_message = "Provide a valid Kubernetes namespace name."
  }
}

variable "chart_version" {
  description = "Pinned sm-operator Helm chart version."
  type        = string
  default     = "2.0.3"

  validation {
    condition     = var.chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.chart_version))
    error_message = "Provide an exact semver chart version."
  }
}

variable "api_url" {
  description = "Bitwarden API endpoint (US, EU, or self-hosted)."
  type        = string
  default     = "https://api.bitwarden.com"

  validation {
    condition     = var.api_url != null && can(regex(local.https_url_pattern, var.api_url))
    error_message = "Provide an HTTPS Bitwarden API URL."
  }
}

variable "identity_url" {
  description = "Bitwarden identity endpoint matching the API endpoint."
  type        = string
  default     = "https://identity.bitwarden.com"

  validation {
    condition     = var.identity_url != null && can(regex(local.https_url_pattern, var.identity_url))
    error_message = "Provide an HTTPS Bitwarden identity URL."
  }
}
