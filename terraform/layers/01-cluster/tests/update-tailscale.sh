#!/bin/bash
set -euo pipefail

root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
# Substitute temporary binaries and a simulated running executable.
# shellcheck disable=SC2016
sed -e 's|/usr/local/bin/tailscale|"$root/cli"|' \
    -e 's|/usr/local/sbin/tailscaled|"$root/daemon"|' \
    -e 's|/proc/$pid/exe|$root/running|' \
    -e 's/\r$//' "$(dirname "$0")/../update-tailscale.sh" > "$root/update"
cd "$root"
export root
base=tailscale_1.2.3_amd64
mkdir "$base"
printf '#!/bin/sh\necho 1.0.0\n' > cli
printf '#!/bin/sh\necho 1.2.3\n' > "$base/tailscale"
chmod +x cli "$base/tailscale"
cp cli daemon
cp "$base/tailscale" "$base/tailscaled"
tar -czf fixture.tgz "$base"

uname() { echo x86_64; }
curl() {
  if [[ "$*" == *.sha256 ]]; then
    if [[ "${scenario:-}" == corrupt ]]; then echo invalid; else sha256sum "$root/fixture.tgz" | cut -d' ' -f1; fi
  else
    cp "$root/fixture.tgz" release.tgz
  fi
}
systemctl() {
  if [[ "$1" == show ]]; then echo 42; return; fi
  "$root/daemon" >> "$root/restarts"
  ln -f "$root/daemon" "$root/running"
}
timeout() { [[ "${scenario:-}" != unhealthy ]]; }
sleep() { :; }
export -f uname curl systemctl timeout sleep

if scenario=corrupt bash update 1.2.3; then exit 1; fi
[[ ! -e restarts && $(./cli) == 1.0.0 ]]
if scenario=unhealthy bash update 1.2.3; then exit 1; fi
[[ $(./cli) == 1.0.0 && $(./daemon) == 1.0.0 ]]
scenario=upgrade bash update 1.2.3
[[ $(./cli) == 1.2.3 && $(./daemon) == 1.2.3 ]]
scenario=current bash update 1.2.3
[[ $(cat restarts) == $'1.2.3\n1.0.0\n1.2.3' ]]
