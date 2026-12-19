apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
%{ for name in ["gatewayclasses", "gateways", "httproutes", "grpcroutes", "referencegrants", "tlsroutes", "backendtlspolicies"] ~}
  - https://raw.githubusercontent.com/kubernetes-sigs/gateway-api/${version}/config/crd/standard/gateway.networking.k8s.io_${name}.yaml
%{ endfor ~}
