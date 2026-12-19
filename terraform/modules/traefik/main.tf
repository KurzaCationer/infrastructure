resource "helm_release" "traefik" {
  name             = var.release_name
  namespace        = var.namespace
  create_namespace = true
  repository       = "https://traefik.github.io/charts"
  chart            = "traefik"
  version          = var.chart_version
  atomic           = true
  timeout          = 600
  values = [
    file("${path.module}/values/traefik.yaml"),
    yamlencode({
      providers = {
        kubernetesGateway = {
          statusAddress = {
            ip      = var.public_ingress_ipv4
            service = { enabled = false }
          }
        }
      }
    })
  ]
}
