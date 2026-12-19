variable "public_ingress_ipv4" {
  description = "Public origin IPv4 address advertised on Gateway status."
  type        = string

  validation {
    condition     = var.public_ingress_ipv4 != null && !strcontains(var.public_ingress_ipv4, ":") && can(cidrhost("${var.public_ingress_ipv4}/32", 0))
    error_message = "Provide a valid IPv4 address for public ingress."
  }
}

variable "release_name" {
  description = "Helm release name for Traefik."
  type        = string
  default     = "traefik"

  validation {
    condition     = var.release_name != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.release_name))
    error_message = "Provide a valid DNS-label Helm release name."
  }
}

variable "namespace" {
  description = "Kubernetes namespace where Traefik is installed."
  type        = string
  default     = "traefik"

  validation {
    condition     = var.namespace != null && can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.namespace))
    error_message = "Provide a valid Kubernetes namespace name."
  }
}

variable "chart_version" {
  description = "Pinned Traefik Helm chart version."
  type        = string
  default     = "42.4.3"

  validation {
    condition     = var.chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.chart_version))
    error_message = "Provide an exact semver chart version."
  }
}
