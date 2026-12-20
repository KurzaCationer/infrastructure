mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = {
      value = "mock-secret-value"
    }
  }
}
mock_provider "hcloud" {}

override_module {
  target = module.cluster
  outputs = {
    kubeconfig                             = "test-kubeconfig"
    control_planes_public_ipv4             = ["192.0.2.10"]
    tailscale_control_plane_magicdns_hosts = { node = "node.test-tailnet.ts.net" }
    tailscale_agent_magicdns_hosts         = {}
    control_planes                         = { node = { id = 1 } }
    agents                                 = {}
  }
}

variables {
  tailscale_auth_key        = "test-enrollment-key"
  tailscale_magicdns_domain = "test-tailnet.ts.net"
}

run "valid_inputs" {
  command = plan

  assert {
    condition = (
      output.public_ingress_ipv4 == "192.0.2.10" &&
      output.control_plane_hostname == "node.test-tailnet.ts.net" &&
      local.enabled_architectures == ["arm"]
    )
    error_message = "Cluster must export single-node outputs and select ARM for cax servers."
  }

  assert {
    condition = (
      local.tailscale_nodes["node"].id == "1" &&
      local.tailscale_nodes["node"].host == "node.test-tailnet.ts.net" &&
      length(local.tailscale_update_sha256) == 64 &&
      tolist(terraform_data.tailscale_version["node"].triggers_replace) == tolist([
        "1",
        local.tailscale_node_version,
        local.tailscale_update_sha256,
      ])
    )
    error_message = "Cluster must track control-plane node ID, Tailscale version, and upgrade script digest."
  }

  assert {
    condition = (
      toset([for r in local.cloudflare_firewall_rules : r.port]) == toset(["80", "443"]) &&
      alltrue([
        for r in local.cloudflare_firewall_rules :
        r.direction == "in" &&
        r.protocol == "tcp" &&
        !contains(r.source_ips, "0.0.0.0/0") &&
        !contains(r.source_ips, "::/0") &&
        length(r.source_ips) == length(local.cloudflare_proxy_cidrs)
      ])
    )
    error_message = "Cluster firewall rules must allow TCP 80 and 443 only from Cloudflare proxy CIDRs."
  }
}

run "x86_server_architecture" {
  command = plan
  variables { server_type = "cx22" }

  assert {
    condition     = local.enabled_architectures == ["x86"]
    error_message = "Non-cax server types must select x86 architecture."
  }
}

run "invalid_parameter_prefix" {
  command = plan
  variables { parameter_prefix = "no-leading-slash" }
  expect_failures = [var.parameter_prefix]
}

run "empty_aws_region" {
  command = plan
  variables { aws_region = "   " }
  expect_failures = [var.aws_region]
}

run "empty_auth_key" {
  command = plan
  variables { tailscale_auth_key = "   " }
  expect_failures = [var.tailscale_auth_key]
}

run "null_auth_key" {
  command = plan
  variables { tailscale_auth_key = null }
  expect_failures = [var.tailscale_auth_key]
}

run "invalid_suffix" {
  command = plan
  variables { tailscale_magicdns_domain = "test.ts.net.example" }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "invalid_label" {
  command = plan
  variables { tailscale_magicdns_domain = "-test.ts.net" }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "null_domain" {
  command = plan
  variables { tailscale_magicdns_domain = null }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "invalid_cluster_name" {
  command = plan
  variables { cluster_name = "Bad_Cluster" }
  expect_failures = [var.cluster_name]
}

run "invalid_location" {
  command = plan
  variables { location = "ash" }
  expect_failures = [var.location]
}

run "invalid_server_type" {
  command = plan
  variables { server_type = "CAX 21" }
  expect_failures = [var.server_type]
}

run "test_ephemeral_requires_ci_flag" {
  command = plan
  variables {
    profile = "test-ephemeral"
  }
  expect_failures = [var.allow_test_ephemeral_apply]
}

run "test_ephemeral_profile" {
  command = plan
  variables {
    profile                    = "test-ephemeral"
    allow_test_ephemeral_apply = true
  }

  assert {
    condition = (
      local.effective_parameter_prefix == "/kurza-recovery-test" &&
      local.effective_cluster_name == "kurza-recovery-test" &&
      output.cluster_name == "kurza-recovery-test" &&
      output.location == "nbg1" &&
      local.profile_data.tailscale.nodeTag == "tag:kurza-test-cluster"
    )
    error_message = "test-ephemeral cluster profile must isolate prefix, cluster name, and Tailscale node tag."
  }
}
