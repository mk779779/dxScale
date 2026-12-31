{{- define "dxscale.name" -}}
{{- printf "%s-%s" .root.Release.Name .role -}}
{{- end -}}

{{- define "dxscale.labels" -}}
app.kubernetes.io/name: dxscale
app.kubernetes.io/instance: {{ .root.Release.Name | quote }}
app.kubernetes.io/component: {{ .role | quote }}
{{- end -}}

{{- define "dxscale.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "dxscale.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "dxscale.image" -}}
image: {{ printf "%s@%s" .Values.image.repository .Values.image.digest | quote }}
imagePullPolicy: {{ .Values.image.pullPolicy }}
{{- end -}}

{{- define "dxscale.databaseEnv" -}}
- name: DXSCALE_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .name | quote }}
      key: {{ .key | quote }}
{{- end -}}

{{- define "dxscale.temporalEnv" -}}
- name: DXSCALE_TEMPORAL_ADDRESS
  value: {{ .address | quote }}
- name: DXSCALE_TEMPORAL_NAMESPACE
  value: {{ .namespace | quote }}
- name: DXSCALE_TEMPORAL_TASK_QUEUE
  value: {{ .taskQueue | quote }}
{{- end -}}

{{- define "dxscale.artifactEnv" -}}
{{- with .endpointUrl }}
- name: DXSCALE_S3_ENDPOINT_URL
  value: {{ . | quote }}
{{- end }}
{{- with .publicEndpointUrl }}
- name: DXSCALE_S3_PUBLIC_ENDPOINT_URL
  value: {{ . | quote }}
{{- end }}
- name: DXSCALE_S3_BUCKET
  value: {{ .bucket | quote }}
- name: DXSCALE_S3_REGION
  value: {{ .region | quote }}
- name: DXSCALE_S3_ACCESS_KEY_ID
  valueFrom:
    secretKeyRef:
      name: {{ .credentials.name | quote }}
      key: {{ .credentials.accessKeyIdKey | quote }}
- name: DXSCALE_S3_SECRET_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .credentials.name | quote }}
      key: {{ .credentials.secretAccessKeyKey | quote }}
{{- end -}}

{{- define "dxscale.schemaEnv" -}}
- name: DXSCALE_CHART_SCHEMA_REVISION
  value: {{ .Values.migration.revision | quote }}
{{- end -}}
