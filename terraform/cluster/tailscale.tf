locals {
  tailscale_nodes = merge(
    { for key, host in module.cluster.tailscale_control_plane_magicdns_hosts : "control-plane:${key}" => {
      host = host
      id   = module.cluster.control_planes[key].id
    } },
    { for key, host in module.cluster.tailscale_agent_magicdns_hosts : "agent:${key}" => {
      host = host
      id   = module.cluster.agents[key].id
    } }
  )
  tailscale_update = replace(file("${path.module}/update-tailscale.sh"), "\r\n", "\n")
}

# cloud-init only installs on first boot. Keep node IDs stable across upgrades.
resource "terraform_data" "tailscale_version" {
  for_each = local.tailscale_nodes

  triggers_replace = [each.value.id, local.tailscale_node_version, sha256(local.tailscale_update)]
  depends_on       = [terraform_data.cilium_tailscale_sysctl]

  connection {
    type        = "ssh"
    user        = "root"
    host        = each.value.host
    private_key = data.bitwarden-secrets_secret.ssh_private_key.value
    timeout     = "5m"
  }

  # The transient service survives a lost SSH connection during the restart.
  provisioner "remote-exec" {
    inline = [<<-EOT
      set -eu
      script=$(mktemp)
      trap 'rm -f "$script"' EXIT
      cat > "$script" <<'SCRIPT'
      ${local.tailscale_update}
      SCRIPT
      systemd-run --wait --collect /bin/bash "$script" '${local.tailscale_node_version}'
    EOT
    ]
  }

  # Open a fresh connection through the upgraded daemon.
  provisioner "remote-exec" {
    inline = ["tailscale ip -4 && test \"$(tailscale version | head -1)\" = '${local.tailscale_node_version}'"]
  }
}
