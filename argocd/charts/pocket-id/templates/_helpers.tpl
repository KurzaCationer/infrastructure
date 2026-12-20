{{- define "pocket-id.host" -}}
{{- required "Missing pocket-host.txt" (.Files.Get "pocket-host.txt" | trim) -}}
{{- end -}}
