#!/usr/bin/env bash
# Use the exact Packer bundle shipped with the pinned kube-hetzner module.
set -euo pipefail
cd "$(dirname "$0")/../terraform/layers/01-cluster"
arch=${1:-arm}
case "$arch" in arm|x86|both|verify) ;; *) echo "Expected arm, x86, both or verify" >&2; exit 2 ;; esac

terraform get
cd .terraform/modules/cluster/packer-template
# Pin the manifest separately so a module update cannot silently change the trust roots.
echo 'c914f1ba0d35f5dc31f3e97ec92db68c001ebc25928a649bca4b81e25940f744  security-bundle.sha256' | sha256sum --check
sha256sum --check security-bundle.sha256
if [[ "$arch" == verify ]]; then exit 0; fi

: "${HCLOUD_TOKEN:?Set HCLOUD_TOKEN}"
bash scripts/install-verified-packer-plugin-hcloud.sh
export PKR_VAR_x86_server_type="${PKR_VAR_x86_server_type:-cpx22}"
template=hcloud-leapmicro-snapshots.pkr.hcl
packer validate -var=selinux_package_to_install=k3s "$template"
selection=()
if [[ "$arch" != both ]]; then selection=("-only=hcloud.leapmicro-$arch-snapshot"); fi
packer build -var=selinux_package_to_install=k3s "${selection[@]}" "$template"
