mock_provider "helm" {}

variables {
  url = "https://argocd.test.ts.net"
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
      yamldecode(helm_release.argocd.values[1]).configs.cm.url == "https://argocd.test.ts.net"
    )
    error_message = "Argo CD must configure the supplied URL, RBAC admin group, and default Tailscale ingress."
  }
}

run "custom_names_and_tags" {
  command = plan
  variables {
    release_name          = "gitops"
    namespace             = "gitops-system"
    admin_group           = "platform-admins"
    root_application_name = "cluster-root"
    ingress_hostname      = "gitops"
    proxy_group_name      = "gitops-ingress"
    proxy_group_tags      = ["tag:proxy-a", "tag:proxy-b"]
    ingress_tags          = ["tag:gitops-a", "tag:gitops-b"]
  }

  assert {
    condition = (
      yamldecode(helm_release.argocd.values[0]).fullnameOverride == "gitops" &&
      strcontains(helm_release.argocd.values[0], "tag:proxy-a") &&
      strcontains(helm_release.argocd.values[0], "tag:gitops-a,tag:gitops-b") &&
      strcontains(helm_release.argocd.values[0], "cluster-root") &&
      strcontains(helm_release.argocd.values[0], "g, platform-admins, role:admin")
    )
    error_message = "Custom release names, RBAC group, root Application name, and tags must propagate into Helm values."
  }
}

run "reject_http_url" {
  command = plan
  variables {
    url = "http://argocd.test.ts.net"
  }
  expect_failures = [var.url]
}

run "reject_null_url" {
  command = plan
  variables {
    url = null
  }
  expect_failures = [var.url]
}

run "reject_invalid_admin_group" {
  command = plan
  variables {
    admin_group = "bad,group"
  }
  expect_failures = [var.admin_group]
}

run "reject_untagged_proxy_group" {
  command = plan
  variables {
    proxy_group_tags = ["proxy"]
  }
  expect_failures = [var.proxy_group_tags]
}

run "reject_empty_ingress_tags" {
  command = plan
  variables {
    ingress_tags = []
  }
  expect_failures = [var.ingress_tags]
}
