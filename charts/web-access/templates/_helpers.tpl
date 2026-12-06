{{- /*
  Required explicit identity (never derived from .Release.Name / .Release.Namespace).
*/ -}}
{{- define "web-access.name" -}}
  {{- required "name is required" .Values.name -}}
{{- end -}}

{{- define "web-access.namespace" -}}
  {{- required "namespace is required" .Values.namespace -}}
{{- end -}}
