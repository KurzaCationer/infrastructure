variables {
  nodes = {
    control-plane-1 = {
      id   = "123"
      host = "node.test-tailnet.ts.net"
    }
  }
  tailscale_version = "1.106.6"
  ssh_private_key   = "test-private-key"
}

run "valid_single_node" {
  command = plan

  assert {
    condition     = output.node_keys == tolist(["control-plane-1"])
    error_message = "Expected node_keys to list control-plane-1."
  }

  assert {
    condition     = output.tailscale_version == "1.106.6" && length(output.script_sha256) == 64
    error_message = "Expected exact target version and SHA-256 script digest."
  }

  assert {
    condition = tolist(terraform_data.tailscale_version["control-plane-1"].triggers_replace) == tolist([
      "123",
      "1.106.6",
      output.script_sha256,
    ])
    error_message = "Upgrade trigger must track node ID, version, and upgrade script digest."
  }
}

run "empty_nodes" {
  command = plan
  variables {
    nodes = {}
  }

  assert {
    condition     = length(output.node_keys) == 0
    error_message = "An empty node map must plan zero upgrade resources."
  }
}

run "reject_invalid_version" {
  command = plan
  variables {
    tailscale_version = "v1.106.6"
  }
  expect_failures = [var.tailscale_version]
}

run "reject_empty_node_host" {
  command = plan
  variables {
    nodes = {
      bad = { id = "1", host = " " }
    }
  }
  expect_failures = [var.nodes]
}

run "reject_null_key" {
  command = plan
  variables {
    ssh_private_key = null
  }
  expect_failures = [var.ssh_private_key]
}

run "reject_invalid_timeout" {
  command = plan
  variables {
    ssh_timeout = "forever"
  }
  expect_failures = [var.ssh_timeout]
}
