mock_provider "helm" {}

variables {
  public_ingress_ipv4 = "192.0.2.10"
}

run "valid_configuration" {
  command = apply

  assert {
    condition = (
      output.namespace == "traefik" &&
      output.release_name == "traefik" &&
      yamldecode(helm_release.traefik.values[0]).deployment.kind == "DaemonSet" &&
      yamldecode(helm_release.traefik.values[0]).service.spec.type == "ClusterIP" &&
      yamldecode(helm_release.traefik.values[0]).providers.kubernetesGateway.enabled &&
      yamldecode(helm_release.traefik.values[1]).providers.kubernetesGateway.statusAddress == {
        ip      = "192.0.2.10"
        service = { enabled = false }
      }
    )
    error_message = "Traefik must run as a ClusterIP DaemonSet advertising the supplied IPv4 address."
  }
}

run "reject_invalid_ipv4" {
  command = plan
  variables {
    public_ingress_ipv4 = "2001:db8::1"
  }
  expect_failures = [var.public_ingress_ipv4]
}

run "reject_null_ipv4" {
  command = plan
  variables {
    public_ingress_ipv4 = null
  }
  expect_failures = [var.public_ingress_ipv4]
}

run "reject_invalid_chart_version" {
  command = plan
  variables {
    chart_version = "42.x"
  }
  expect_failures = [var.chart_version]
}
