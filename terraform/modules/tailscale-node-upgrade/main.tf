locals {
  tailscale_update        = replace(file("${path.module}/update-tailscale.sh"), "\r\n", "\n")
  tailscale_update_sha256 = sha256(local.tailscale_update)
}

# cloud-init only installs on first boot. Keep node IDs stable across upgrades.
resource "terraform_data" "tailscale_version" {
  for_each = var.nodes

  triggers_replace = [each.value.id, var.tailscale_version, local.tailscale_update_sha256]

  connection {
    type        = "ssh"
    user        = var.ssh_user
    host        = each.value.host
    private_key = var.ssh_private_key
    timeout     = var.ssh_timeout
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
      systemd-run --wait --collect /bin/bash "$script" '${var.tailscale_version}'
    EOT
    ]
  }

  # Open a fresh connection through the upgraded daemon.
  provisioner "remote-exec" {
    inline = ["tailscale ip -4 && test \"$(tailscale version | head -1)\" = '${var.tailscale_version}'"]
  }
}
