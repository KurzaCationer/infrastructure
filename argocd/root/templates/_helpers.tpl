{{- /*
Backward-compatible production fallbacks used ONLY while Argo CD renders
argocd/root with the legacy 4-key valuesObject (publicIPv4,
encryptionKeyParameterName, apiKeyParameterName, argocdUrl) during migration.
Always gate on hasKey so empty lists/maps passed by recovery-test are never
overwritten or deep-merged.
*/ -}}

{{- define "root.repoUrl" -}}
{{- if hasKey .Values "repoUrl" }}{{ .Values.repoUrl }}{{- else }}https://github.com/KurzaCationer/infrastructure.git{{- end -}}
{{- end -}}

{{- define "root.targetRevision" -}}
{{- if hasKey .Values "targetRevision" }}{{ .Values.targetRevision }}{{- else }}main{{- end -}}
{{- end -}}

{{- define "root.awsRegion" -}}
{{- if hasKey .Values "awsRegion" }}{{ .Values.awsRegion }}{{- else }}eu-central-1{{- end -}}
{{- end -}}

{{- define "root.parameterPrefix" -}}
{{- if hasKey .Values "parameterPrefix" }}{{ .Values.parameterPrefix }}{{- else }}/kurza-infrastructure{{- end -}}
{{- end -}}

{{- define "root.acmeEmail" -}}
{{- if hasKey .Values "acmeEmail" }}{{ .Values.acmeEmail }}{{- else }}mail@kurza.nl{{- end -}}
{{- end -}}

{{- define "root.pocketHost" -}}
{{- if hasKey .Values "pocketHost" }}{{ .Values.pocketHost }}{{- else }}auth.kurza.nl{{- end -}}
{{- end -}}

{{- define "root.pocketSectionName" -}}
{{- if hasKey .Values "pocketSectionName" }}{{ .Values.pocketSectionName }}{{- else }}kurza-nl-https{{- end -}}
{{- end -}}

{{- define "root.pocketDnsLabel" -}}
{{- if hasKey .Values "pocketDnsLabel" }}{{ .Values.pocketDnsLabel }}{{- else }}infrastructure.kurza.nl/public-dns{{- end -}}
{{- end -}}

{{- define "root.defaultAccountsJson" -}}
{"external-dns":{"parameterName":"/kurza-infrastructure/networking/cloudflare-external-dns-token","tokenKey":"api-token","namespaceLabel":"infrastructure.kurza.nl/public-ingress","dnsLabel":"infrastructure.kurza.nl/public-dns","txtOwnerId":"kurza-infrastructure","zones":[{"name":"kurza.nl","apex":"kurza-nl-root-https","wildcard":"kurza-nl-https"},{"name":"dylannas.nl","apex":"dylannas-nl-root-https","wildcard":"dylannas-nl-https"}]},"external-dns-melanie":{"parameterName":"/kurza-infrastructure/networking/cloudflare-external-dns-melanie-token","tokenKey":"api-token-melanie","namespaceLabel":"infrastructure.melanievandegraaf.nl/public-ingress","dnsLabel":"infrastructure.melanievandegraaf.nl/public-dns","txtOwnerId":"tenchi-infrastructure","zones":[{"name":"melanievandegraaf.nl","apex":"melanievandegraaf-nl-https","wildcard":"melanievandegraaf-nl-wildcard-https"}]}}
{{- end -}}

{{- define "root.accountsJson" -}}
{{- if hasKey .Values "accounts" }}{{ toJson .Values.accounts }}{{- else }}{{ include "root.defaultAccountsJson" . }}{{- end -}}
{{- end -}}

{{- define "root.defaultTailscaleJson" -}}
{"operatorHostname":"kurza-k8s-operator","operatorTag":"tag:kurza-k8s-operator","nodeTag":"tag:kurza-cluster","proxyTag":"tag:kurza-k8s-proxy","ingressTag":"tag:kurza-argocd","ciTag":"tag:ci","proxyGroup":"argocd-ingress","ingressName":"argocd","serviceHost":"argocd","serviceName":"svc:argocd"}
{{- end -}}

{{- define "root.tailscaleJson" -}}
{{- if hasKey .Values "tailscale" }}{{ toJson .Values.tailscale }}{{- else }}{{ include "root.defaultTailscaleJson" . }}{{- end -}}
{{- end -}}

{{- define "root.defaultAllowedNamespacesJson" -}}
["tailscale","external-dns","external-dns-melanie","pocket-id","cert-manager"]
{{- end -}}

{{- define "root.allowedNamespacesJson" -}}
{{- if hasKey .Values "allowedNamespaces" }}{{ toJson .Values.allowedNamespaces }}{{- else }}{{ include "root.defaultAllowedNamespacesJson" . }}{{- end -}}
{{- end -}}

{{- define "root.includeShowcase" -}}
{{- if hasKey .Values "includeApps" }}{{ has "showcase-portfolio" (.Values.includeApps | default list) }}{{- else }}true{{- end -}}
{{- end -}}

{{- define "root.includeDmc" -}}
{{- if hasKey .Values "includeApps" }}{{ has "declarative-machine-config" (.Values.includeApps | default list) }}{{- else }}true{{- end -}}
{{- end -}}
