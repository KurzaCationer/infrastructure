apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - https://raw.githubusercontent.com/kubernetes-sigs/gateway-api/${version}/config/crd/standard/gateway.networking.k8s.io_tlsroutes.yaml
  - https://raw.githubusercontent.com/kubernetes-sigs/gateway-api/${version}/config/crd/standard/gateway.networking.k8s.io_backendtlspolicies.yaml
