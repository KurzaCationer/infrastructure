mock_provider "bitwarden-secrets" {}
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
  bitwarden_secret_ids = {
    hcloud_token    = "01234567-89ab-cdef-ABCD-000000000001"
    ssh_public_key  = "00000000-0000-0000-0000-000000000002"
    ssh_private_key = "00000000-0000-0000-0000-000000000003"
    cf_waf_token    = "validated-by-the-workflow"
  }
}

run "valid_inputs" {
  command = plan
}

run "malformed_token_id" {
  command = plan
  variables {
    bitwarden_secret_ids = merge(var.bitwarden_secret_ids, { hcloud_token = "invalid" })
  }
  expect_failures = [var.bitwarden_secret_ids]
}

run "empty_public_key_id" {
  command = plan
  variables {
    bitwarden_secret_ids = merge(var.bitwarden_secret_ids, { ssh_public_key = "" })
  }
  expect_failures = [var.bitwarden_secret_ids]
}

run "null_private_key_id" {
  command = plan
  variables {
    bitwarden_secret_ids = merge(var.bitwarden_secret_ids, { ssh_private_key = null })
  }
  expect_failures = [var.bitwarden_secret_ids]
}

run "null_credentials" {
  command = plan
  variables {
    bitwarden_secret_ids = null
  }
  expect_failures = [var.bitwarden_secret_ids]
}

run "invalid_suffix" {
  command = plan
  variables {
    tailscale_magicdns_domain = "test.ts.net.example"
  }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "invalid_label" {
  command = plan
  variables {
    tailscale_magicdns_domain = "-test.ts.net"
  }
  expect_failures = [var.tailscale_magicdns_domain]
}

run "null_domain" {
  command = plan
  variables {
    tailscale_magicdns_domain = null
  }
  expect_failures = [var.tailscale_magicdns_domain]
}
