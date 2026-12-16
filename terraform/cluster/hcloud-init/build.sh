#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
: "${HCLOUD_TOKEN:?Export the Hetzner project Read & Write API token as HCLOUD_TOKEN.}"

# Keep the complete upstream image verification bundle intact.
sha256sum --check security-bundle.sha256
bash scripts/install-verified-packer-plugin-hcloud.sh

# Prepare both architectures for k3s; pass -only to build just one if desired.
# Keep local server choices outside the checksum-protected upstream template.
export PKR_VAR_x86_server_type="${PKR_VAR_x86_server_type:-cpx22}"
packer validate -var=selinux_package_to_install=k3s hcloud-leapmicro-snapshots.pkr.hcl
packer build -var=selinux_package_to_install=k3s "$@" hcloud-leapmicro-snapshots.pkr.hcl
