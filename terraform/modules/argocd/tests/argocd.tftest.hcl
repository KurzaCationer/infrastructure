mock_provider "helm" {}

variables {
  url = "https://argocd.test.ts.net"
}

run "custom_names" {
  command = plan
  variables {
    release_name          = "gitops"
    namespace             = "gitops-system"
    admin_group           = "platform-admins"
    root_application_name = "cluster-root"
    proxy_group_name      = "gitops-ingress"
  }

  assert {
    condition = (
      yamldecode(helm_release.argocd.values[0]).fullnameOverride == "gitops" &&
      strcontains(helm_release.argocd.values[0], "gitops-ingress") &&
      strcontains(helm_release.argocd.values[0], "cluster-root") &&
      strcontains(helm_release.argocd.values[0], "g, platform-admins, role:admin")
    )
    error_message = "Custom release names, RBAC group, root Application name, and ProxyGroup name must propagate into Helm values."
  }
}

run "default_configuration" {
  command = apply

  assert {
    condition = (
      output.namespace == "argocd" &&
      output.release_name == "argocd" &&
      output.url == "https://argocd.test.ts.net" &&
      output.admin_group == "argocd-admins" &&
      yamldecode(helm_release.argocd.values[0]).configs.rbac["policy.csv"] == "g, argocd-admins, role:admin\n" &&
      yamldecode(helm_release.argocd.values[1]).configs.cm.url == "https://argocd.test.ts.net" &&
      strcontains(helm_release.argocd.values[0], "argocd-tailscale-cleanup") &&
      !strcontains(helm_release.argocd.values[0], "kind: ProxyGroup") &&
      !strcontains(helm_release.argocd.values[0], "kind: Ingress")
    )
    error_message = "Argo CD bootstrap must configure URL, RBAC admin group, and pre-delete cleanup without ProxyGroup or Ingress."
  }
}

run "reject_http_url" {
  command = plan
  variables { url = "http://argocd.test.ts.net" }
  expect_failures = [var.url]
}

run "reject_null_url" {
  command = plan
  variables { url = null }
  expect_failures = [var.url]
}

run "reject_invalid_admin_group" {
  command = plan
  variables { admin_group = "bad,group" }
  expect_failures = [var.admin_group]
}
