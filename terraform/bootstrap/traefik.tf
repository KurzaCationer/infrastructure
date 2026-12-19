resource "helm_release" "traefik" {
  name             = "traefik"
  namespace        = "traefik"
  create_namespace = true
  repository       = "https://traefik.github.io/charts"
  chart            = "traefik"
  version          = "42.4.3"
  atomic           = true
  timeout          = 600
  values = [
    file("${path.module}/values/traefik.yaml"),
    yamlencode({
      providers = {
        kubernetesGateway = {
          statusAddress = {
            ip      = data.terraform_remote_state.cluster.outputs.public_ingress_ipv4
            service = { enabled = false }
          }
        }
      }
    })
  ]
}
