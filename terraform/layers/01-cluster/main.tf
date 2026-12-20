locals {
  profile_data               = jsondecode(file("${path.module}/../../../environments/${var.profile}.json"))
  effective_parameter_prefix = coalesce(var.parameter_prefix, local.profile_data.parameterPrefix)
  effective_cluster_name     = coalesce(var.cluster_name, local.profile_data.clusterName)

  gateway_api_version    = "v1.6.3"
  tailscale_node_version = "1.106.6"
  enabled_architectures  = startswith(var.server_type, "cax") ? ["arm"] : ["x86"]

  tailscale_nodes = {
    for key, host in module.cluster.tailscale_control_plane_magicdns_hosts : key => {
      id   = tostring(module.cluster.control_planes[key].id)
      host = host
    }
  }
}

module "cluster" {
  source  = "kube-hetzner/kube-hetzner/hcloud"
  version = "3.3.0"

  providers = {
    hcloud = hcloud
  }

  cluster_name    = local.effective_cluster_name
  hcloud_token    = data.aws_ssm_parameter.hcloud_token.value
  ssh_public_key  = trimspace(data.aws_ssm_parameter.ssh_public_key.value)
  ssh_private_key = data.aws_ssm_parameter.ssh_private_key.value

  enabled_architectures = local.enabled_architectures
  network_region        = "eu-central"

  # Enroll before Terraform's first SSH connection, with no public SSH/API rule.
  node_transport_mode      = "tailscale"
  firewall_ssh_source      = null
  firewall_kube_api_source = null
  tailscale_auth_key       = var.tailscale_auth_key
  tailscale_node_transport = {
    bootstrap_mode  = "cloud_init"
    version         = local.tailscale_node_version
    magicdns_domain = var.tailscale_magicdns_domain
    auth = {
      mode                         = "auth_key"
      advertise_tags_control_plane = [local.profile_data.tailscale.nodeTag]
    }
    routing = {
      advertise_node_private_routes = false
    }
    ssh = {
      enable_tailscale_ssh = true
    }
  }

  control_plane_nodepools = [{
    name        = "control-plane"
    server_type = var.server_type
    location    = var.location
    os          = "leapmicro"
    count       = 1
    labels      = []
    taints      = []
  }]

  agent_nodepools                   = []
  allow_scheduling_on_control_plane = true

  cni_plugin            = "flannel"
  enable_network_policy = true
  enable_kube_proxy     = true

  # Install the standard channel once, before the bootstrap Helm release.
  # The module's built-in Gateway installer omits two CRDs watched by Traefik.
  ingress_controller = "none"
  user_kustomizations = {
    "1" = {
      source_folder        = "${path.module}/gateway-api"
      kustomize_parameters = { version = local.gateway_api_version }
      apply_options        = ["--server-side"]
    }
  }

  extra_firewall_rules = local.cloudflare_firewall_rules

  # Keep this single-node cluster's upgrades manual.
  automatically_upgrade_os         = false
  automatically_upgrade_kubernetes = false
  create_kubeconfig                = false
  create_kustomization             = false
}
