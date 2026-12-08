{{- define "bankmate.name" -}}{{ .Release.Name }}{{- end }}

{{- define "bankmate.labels" -}}
app.kubernetes.io/part-of: bankmate
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "bankmate.selector" -}}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{- define "bankmate.secretName" -}}
{{ .Values.existingSecret | default (printf "%s-secrets" .Release.Name) }}
{{- end }}

{{- define "bankmate.pgHost" -}}
{{ .Values.postgres.host | default (printf "%s-postgres" .Release.Name) }}
{{- end }}

{{- define "bankmate.image" -}}
image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
imagePullPolicy: {{ .Values.image.pullPolicy }}
{{- end }}

{{/* Ограничения контейнера: не root, только чтение ФС, без привилегий */}}
{{- define "bankmate.podSecurity" -}}
automountServiceAccountToken: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  fsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- define "bankmate.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
{{- end }}

{{/* /tmp — единственное место для записи; /certs — сертификат и ключ ТОЛЬКО этого сервиса */}}
{{- define "bankmate.tmpVolume" -}}
volumes:
  - name: tmp
    emptyDir: { sizeLimit: 512Mi }
  {{- if and .tls .root.Values.tls.enabled }}
  - name: tls
    secret: { secretName: {{ .root.Release.Name }}-tls-{{ .tls }}, defaultMode: 0440 }
  {{- end }}
{{- end }}
{{- define "bankmate.tmpMount" -}}
volumeMounts:
  - { name: tmp, mountPath: /tmp }
  {{- if and .tls .root.Values.tls.enabled }}
  - { name: tls, mountPath: /certs, readOnly: true }
  {{- end }}
{{- end }}
{{- define "bankmate.tlsEnv" -}}
{{- if .Values.tls.enabled }}
- { name: TLS_CA_FILE, value: /certs/ca.crt }
- { name: TLS_CERT_FILE, value: /certs/tls.crt }
- { name: TLS_KEY_FILE, value: /certs/tls.key }
{{- end }}
{{- end }}

{{- define "bankmate.secretEnv" -}}
- name: {{ .key }}
  valueFrom:
    secretKeyRef: { name: {{ include "bankmate.secretName" .root }}, key: {{ .key }}{{ if .optional }}, optional: true{{ end }} }
{{- end }}

{{/* Строка подключения: пароль подставляется из секрета через $(VAR) */}}
{{- define "bankmate.dbEnv" -}}
{{ include "bankmate.secretEnv" (dict "root" . "key" "POSTGRES_PASSWORD") }}
- name: DATABASE_URL
  value: "postgresql://{{ .Values.postgres.user }}:$(POSTGRES_PASSWORD)@{{ include "bankmate.pgHost" . }}:5432/{{ .Values.postgres.database }}"
{{ include "bankmate.secretEnv" (dict "root" . "key" "GENBI_READER_PASSWORD") }}
- name: GENBI_DATABASE_URL
  value: "postgresql://bankmate_reader:$(GENBI_READER_PASSWORD)@{{ include "bankmate.pgHost" . }}:5432/{{ .Values.postgres.database }}"
{{ include "bankmate.secretEnv" (dict "root" . "key" "MCP_CORE_PASSWORD") }}
{{ include "bankmate.secretEnv" (dict "root" . "key" "LLM_API_KEY" "optional" true) }}
{{- end }}

{{/* Init-контейнер: ждёт, пока зависимости примут TCP-соединения (до 5 минут) */}}
{{- define "bankmate.waitFor" -}}
{{- $root := .root }}
initContainers:
  - name: wait-for-deps
    {{- include "bankmate.image" $root | nindent 4 }}
    {{- include "bankmate.containerSecurity" $root | nindent 4 }}
    command: ["python", "-c"]
    args:
      - |
        import socket, sys, time
        deps = {{ .deps | toJson }}
        deadline = time.monotonic() + 300
        for dep in deps:
            host, port = dep.rsplit(":", 1)
            while True:
                try:
                    socket.create_connection((host, int(port)), 2).close()
                    print("ready:", dep)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        sys.exit(f"timeout waiting for {dep}")
                    time.sleep(2)
    resources:
      requests: { cpu: 10m, memory: 32Mi }
      limits: { memory: 64Mi }
{{- end }}
