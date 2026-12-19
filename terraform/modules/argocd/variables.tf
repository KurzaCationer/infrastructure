locals {
  https_url_pattern = "^https://[a-zA-Z0-9.-]+(:[0-9]+)?(/[^\\s]*)?$"
  dns_label_pattern = "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
}

variable "url" {
  description = "External HTTPS URL where Argo CD is served."
  type        = string

  validation {
    condition     = var.url != null && can(regex(local.https_url_pattern, var.url))
    error_message = "Provide an HTTPS URL for Argo CD."
  }
}

variable "release_name" {
  description = "Helm release name and fullnameOverride for Argo CD."
  type        = string
  default     = "argocd"

  validation {
    condition     = var.release_name != null && can(regex(local.dns_label_pattern, var.release_name))
    error_message = "Provide a valid DNS-label Helm release name."
  }
}

variable "namespace" {
  description = "Kubernetes namespace where Argo CD is installed."
  type        = string
  default     = "argocd"

  validation {
    condition     = var.namespace != null && can(regex(local.dns_label_pattern, var.namespace))
    error_message = "Provide a valid Kubernetes namespace name."
  }
}

variable "chart_version" {
  description = "Pinned argo-cd Helm chart version."
  type        = string
  default     = "10.20.12"

  validation {
    condition     = var.chart_version != null && can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.chart_version))
    error_message = "Provide an exact semver chart version."
  }
}

variable "admin_group" {
  description = "OIDC group name granted role:admin in Argo CD RBAC."
  type        = string
  default     = "argocd-admins"

  validation {
    condition     = var.admin_group != null && can(regex("^[a-zA-Z0-9][a-zA-Z0-9._-]*$", var.admin_group))
    error_message = "Provide a valid RBAC admin group name without whitespace or commas."
  }
}

variable "root_application_name" {
  description = "Name of the GitOps root Application deleted first during pre-delete cleanup."
  type        = string
  default     = "infrastructure"

  validation {
    condition     = var.root_application_name != null && can(regex(local.dns_label_pattern, var.root_application_name))
    error_message = "Provide a valid DNS-label root Application name."
  }
}

variable "ingress_hostname" {
  description = "Short Tailscale MagicDNS hostname requested for the private Argo CD Ingress."
  type        = string
  default     = "argocd"

  validation {
    condition     = var.ingress_hostname != null && can(regex(local.dns_label_pattern, var.ingress_hostname))
    error_message = "Provide a valid DNS-label Tailscale hostname."
  }
}

variable "proxy_group_name" {
  description = "Name of the Tailscale ingress ProxyGroup created for Argo CD."
  type        = string
  default     = "argocd-ingress"

  validation {
    condition     = var.proxy_group_name != null && can(regex(local.dns_label_pattern, var.proxy_group_name))
    error_message = "Provide a valid DNS-label ProxyGroup name."
  }
}

variable "proxy_group_tags" {
  description = "Tailscale ACL tags assigned to the ProxyGroup pods."
  type        = list(string)
  default     = ["tag:kurza-k8s-proxy"]

  validation {
    condition = var.proxy_group_tags != null && length(var.proxy_group_tags) > 0 && alltrue([
      for tag in var.proxy_group_tags : tag != null && startswith(tag, "tag:")
    ])
    error_message = "Provide at least one Tailscale tag starting with tag:."
  }
}

variable "ingress_tags" {
  description = "Tailscale ACL tags assigned to the private Argo CD service."
  type        = list(string)
  default     = ["tag:kurza-argocd"]

  validation {
    condition = var.ingress_tags != null && length(var.ingress_tags) > 0 && alltrue([
      for tag in var.ingress_tags : tag != null && startswith(tag, "tag:")
    ])
    error_message = "Provide at least one Tailscale tag starting with tag:."
  }
}
