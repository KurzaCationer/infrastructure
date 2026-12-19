#!/bin/bash
set -euo pipefail

version=$1
cli=/usr/local/bin/tailscale
daemon=/usr/local/sbin/tailscaled

healthy() {
  local pid
  pid=$(systemctl show -p MainPID --value tailscaled) || return 1
  [[ "$daemon" -ef "/proc/$pid/exe" ]] &&
    [[ "$("$daemon" --version | head -1)" == "$version" ]] &&
    [[ "$("$cli" version | head -1)" == "$version" ]] &&
    timeout 5 "$cli" status >/dev/null
}

if healthy; then exit 0; fi

case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) echo "Unsupported node architecture" >&2; exit 1 ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
base="tailscale_${version}_${arch}"
url="https://pkgs.tailscale.com/stable/$base.tgz"
curl -fsSL --retry 3 --max-time 120 "$url" -o release.tgz
digest=$(curl -fsSL --retry 3 --max-time 30 "$url.sha256")
printf '%s  release.tgz\n' "$digest" | sha256sum -c -
tar -xzf release.tgz "$base/tailscale" "$base/tailscaled"

# Keep the previous binaries until the replacement is serving locally.
cp -p "$cli" old-cli
cp -p "$daemon" old-daemon
activate() {
  install -m 0755 "$1" "$cli.new" &&
    install -m 0755 "$2" "$daemon.new" &&
    mv -f "$cli.new" "$cli" &&
    mv -f "$daemon.new" "$daemon" &&
    systemctl restart tailscaled
}

if activate "$base/tailscale" "$base/tailscaled"; then
  for attempt in {1..30}; do
    if healthy; then exit 0; fi
    sleep 2
  done
fi

echo "Tailscale $version failed health checks, restoring previous binaries" >&2
activate old-cli old-daemon
exit 1
