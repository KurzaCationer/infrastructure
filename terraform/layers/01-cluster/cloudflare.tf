locals {
  # Cloudflare's published proxy networks, verified 2026-10-19.
  # https://www.cloudflare.com/ips-v4/ and https://www.cloudflare.com/ips-v6/
  # Review these lists when Cloudflare changes its origin-facing ranges.
  cloudflare_proxy_cidrs = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22",
    "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
    "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
    "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
  ]

  # These replace the module's single-node public defaults by protocol and port.
  cloudflare_firewall_rules = [for port in ["80", "443"] : {
    description = "Cloudflare proxy only TCP ${port}"
    direction   = "in"
    protocol    = "tcp"
    port        = port
    source_ips  = local.cloudflare_proxy_cidrs
  }]
}
