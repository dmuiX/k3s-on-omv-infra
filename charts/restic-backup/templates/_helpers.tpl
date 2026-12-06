{{- /*
  Explicit identity helpers (never derived from .Release.Name / .Release.Namespace).
*/ -}}
{{- define "restic-backup.name" -}}
  {{- required "name is required" .Values.name -}}
{{- end -}}

{{- define "restic-backup.namespace" -}}
  {{- required "namespace is required" .Values.namespace -}}
{{- end -}}

{{- define "restic-backup.serviceAccountName" -}}
  {{- $jobName := include "restic-backup.name" . -}}
  {{- $saCfg   := default (dict) .Values.serviceAccount -}}
  {{- default $jobName $saCfg.name -}}
{{- end -}}

{{- /*
  Resolved source mount path: defaults to /prometheus in prometheus-tsdb mode and /source in direct mode.
*/ -}}
{{- define "restic-backup.sourceMountPath" -}}
  {{- $source := .Values.source -}}
  {{- if $source.mountPath -}}
    {{- $source.mountPath -}}
  {{- else if eq $source.mode "prometheus-tsdb" -}}
    /prometheus
  {{- else -}}
    /source
  {{- end -}}
{{- end -}}

{{- /*
  Validate that a container image reference is pinned by immutable SHA-256 digest.
*/ -}}
{{- define "restic-backup.validatePinnedImage" -}}
  {{- $label := .label -}}
  {{- $image := default "" .image -}}
  {{- if not (regexMatch "@sha256:[0-9a-f]{64}$" $image) -}}
    {{- fail (printf "%s must be pinned by @sha256 digest (got %q)" $label $image) -}}
  {{- end -}}
{{- end -}}

{{- /*
  Validate all chart configuration invariants fail-closed at render time.
*/ -}}
{{- define "restic-backup.validate" -}}
  {{- $jobName   := include "restic-backup.name" . -}}
  {{- $namespace := include "restic-backup.namespace" . -}}
  {{- $schedule  := required "schedule is required" .Values.schedule -}}
  {{- $repo      := .Values.repository -}}
  {{- $source    := .Values.source -}}
  {{- $restore   := .Values.restoreTest -}}
  {{- $scratch   := $restore.scratch -}}
  {{- $verify    := $restore.verify -}}
  {{- $retention := .Values.retention -}}

  {{- /* --- 1. Image digest pins --- */ -}}
  {{- include "restic-backup.validatePinnedImage" (dict "label" "images.restic" "image" .Values.images.restic) -}}
  {{- if eq $verify.mode "prometheus-tsdb" -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "images.prometheus" "image" .Values.images.prometheus) -}}
  {{- else if eq $verify.mode "victoria-metrics" -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "images.victoriaMetrics" "image" .Values.images.victoriaMetrics) -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "images.alpine" "image" .Values.images.alpine) -}}
  {{- else if eq $verify.mode "victoria-logs" -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "images.victoriaLogs" "image" .Values.images.victoriaLogs) -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "images.alpine" "image" .Values.images.alpine) -}}
  {{- end -}}

  {{- /* --- 2. Repository validation --- */ -}}
  {{- if ne $repo.type "local" -}}
    {{- fail (printf "repository.type %q is unsupported (only \"local\" is currently implemented)" $repo.type) -}}
  {{- end -}}
  {{- $_ := required "repository.host is required" $repo.host -}}
  {{- if not (regexMatch "^[A-Za-z0-9._-]+$" $repo.host) -}}
    {{- fail (printf "repository.host contains unsupported characters: %q" $repo.host) -}}
  {{- end -}}
  {{- $_ := required "repository.local.claimName is required when repository.type=local" $repo.local.claimName -}}
  {{- $_ := required "repository.local.mountPath is required when repository.type=local" $repo.local.mountPath -}}
  {{- $_ := required "repository.passwordSecret.name is required" $repo.passwordSecret.name -}}
  {{- $_ := required "repository.passwordSecret.key is required" $repo.passwordSecret.key -}}
  {{- $credentials := default (dict) $repo.credentials -}}
  {{- if $credentials.enabled -}}
    {{- $kvPath := default (printf "%s/restic-password" $jobName) $credentials.kvPath -}}
    {{- if or (hasPrefix "/" $kvPath) (hasSuffix "/" $kvPath) (contains ".." $kvPath) (hasPrefix "kv/" $kvPath) -}}
      {{- fail (printf "repository.credentials.kvPath must be a clean relative KV path without kv/ prefix (got %q)" $kvPath) -}}
    {{- end -}}
    {{- if not (has (default "Orphan" $credentials.deletionPolicy) (list "Orphan" "Delete")) -}}
      {{- fail (printf "repository.credentials.deletionPolicy must be \"Orphan\" or \"Delete\" (got %q)" $credentials.deletionPolicy) -}}
    {{- end -}}
    {{- $provisioner := default (dict) $credentials.provisioner -}}
    {{- if $provisioner.enabled -}}
      {{- include "restic-backup.validatePinnedImage" (dict "label" "repository.credentials.provisioner.image" "image" $provisioner.image) -}}
    {{- end -}}
  {{- end -}}

  {{- /* --- 3. Source validation --- */ -}}
  {{- if not (has $source.mode (list "direct" "prometheus-tsdb" "victoria-snapshot" "victoria-logs-snapshot")) -}}
    {{- fail (printf "source.mode must be \"direct\", \"prometheus-tsdb\", \"victoria-snapshot\", or \"victoria-logs-snapshot\" (got %q)" $source.mode) -}}
  {{- end -}}
  {{- $_ := required "source.claimName is required" $source.claimName -}}
  {{- $sourceMountPath := include "restic-backup.sourceMountPath" . -}}
  {{- if not (hasPrefix "/" $sourceMountPath) -}}
    {{- fail (printf "source.mountPath must be an absolute path (got %q)" $sourceMountPath) -}}
  {{- end -}}
  {{- if and (has $source.mode (list "direct" "victoria-snapshot" "victoria-logs-snapshot")) (not $source.readOnly) -}}
    {{- fail (printf "source.readOnly must be true when source.mode=%s" $source.mode) -}}
  {{- end -}}
  {{- if eq $source.mode "prometheus-tsdb" -}}
    {{- if $source.readOnly -}}
      {{- fail "source.readOnly must be false when source.mode=prometheus-tsdb (required for owned snapshot cleanup)" -}}
    {{- end -}}
    {{- $_ := required "source.prometheus.adminUrl is required when source.mode=prometheus-tsdb" $source.prometheus.adminUrl -}}
    {{- if not (regexMatch "^https?://" $source.prometheus.adminUrl) -}}
      {{- fail (printf "source.prometheus.adminUrl must start with http:// or https:// (got %q)" $source.prometheus.adminUrl) -}}
    {{- end -}}
    {{- if not (and $source.targetPodLabels (gt (len $source.targetPodLabels) 0)) -}}
      {{- fail "source.targetPodLabels is required when source.mode=prometheus-tsdb (hard podAffinity for RWO co-location)" -}}
    {{- end -}}
    {{- if le (int $source.prometheus.staleSnapshotMinutes) 0 -}}
      {{- fail "source.prometheus.staleSnapshotMinutes must be > 0" -}}
    {{- end -}}
  {{- else if has $source.mode (list "victoria-snapshot" "victoria-logs-snapshot") -}}
    {{- $victoriaSource := default (dict) $source.victoria -}}
    {{- $_ := required (printf "source.victoria.apiUrl is required when source.mode=%s" $source.mode) $victoriaSource.apiUrl -}}
    {{- if not (regexMatch "^https?://" $victoriaSource.apiUrl) -}}
      {{- fail (printf "source.victoria.apiUrl must start with http:// or https:// (got %q)" $victoriaSource.apiUrl) -}}
    {{- end -}}
    {{- if not (and $source.targetPodLabels (gt (len $source.targetPodLabels) 0)) -}}
      {{- fail (printf "source.targetPodLabels is required when source.mode=%s (hard podAffinity for RWO co-location)" $source.mode) -}}
    {{- end -}}
    {{- if not (regexMatch "^[A-Za-z0-9._-]+$" (default "" $victoriaSource.snapshotsSubdir)) -}}
      {{- fail (printf "source.victoria.snapshotsSubdir must be a safe single path component (got %q)" $victoriaSource.snapshotsSubdir) -}}
    {{- end -}}
    {{- if or (contains ".." (default "" $victoriaSource.snapshotsSubdir)) (eq (default "" $victoriaSource.snapshotsSubdir) ".") -}}
      {{- fail (printf "source.victoria.snapshotsSubdir must not traverse directories (got %q)" $victoriaSource.snapshotsSubdir) -}}
    {{- end -}}
    {{- range $pathKey := list "createPath" "deletePath" "listPath" "deleteStalePath" -}}
      {{- $pathVal := default "" (index $victoriaSource $pathKey) -}}
      {{- if not (regexMatch "^/[A-Za-z0-9/_-]+$" $pathVal) -}}
        {{- fail (printf "source.victoria.%s must be a clean absolute HTTP path (got %q)" $pathKey $pathVal) -}}
      {{- end -}}
    {{- end -}}
    {{- if le (int $victoriaSource.staleSnapshotMinutes) 0 -}}
      {{- fail "source.victoria.staleSnapshotMinutes must be > 0" -}}
    {{- end -}}
    {{- if le (int $victoriaSource.snapshotTimeoutSeconds) 0 -}}
      {{- fail "source.victoria.snapshotTimeoutSeconds must be > 0" -}}
    {{- end -}}
  {{- end -}}

  {{- /* --- 4. Scratch & verification validation --- */ -}}
  {{- if not (has $scratch.type (list "ephemeralPvc" "emptyDir")) -}}
    {{- fail (printf "restoreTest.scratch.type must be \"ephemeralPvc\" or \"emptyDir\" (got %q)" $scratch.type) -}}
  {{- end -}}
  {{- if eq $scratch.type "ephemeralPvc" -}}
    {{- $_ := required "restoreTest.scratch.storageClassName is required when restoreTest.scratch.type=ephemeralPvc" $scratch.storageClassName -}}
    {{- $_ := required "restoreTest.scratch.size is required when restoreTest.scratch.type=ephemeralPvc" $scratch.size -}}
  {{- end -}}
  {{- if not (has $verify.mode (list "files" "prometheus-tsdb" "victoria-metrics" "victoria-logs" "custom")) -}}
    {{- fail (printf "restoreTest.verify.mode must be \"files\", \"prometheus-tsdb\", \"victoria-metrics\", \"victoria-logs\", or \"custom\" (got %q)" $verify.mode) -}}
  {{- end -}}
  {{- if eq $verify.mode "files" -}}
    {{- if eq (len (default (list) $verify.files.required)) 0 -}}
      {{- fail "restoreTest.verify.files.required must contain at least one relative path when restoreTest.verify.mode=files" -}}
    {{- end -}}
    {{- range $relPath := $verify.files.required -}}
      {{- if or (empty $relPath) (hasPrefix "/" $relPath) (contains ".." $relPath) -}}
        {{- fail (printf "restoreTest.verify.files.required entry must be a safe relative path (got %q)" $relPath) -}}
      {{- end -}}
    {{- end -}}
  {{- else if eq $verify.mode "prometheus-tsdb" -}}
    {{- $_ := required "restoreTest.verify.prometheus.query is required when restoreTest.verify.mode=prometheus-tsdb" $verify.prometheus.query -}}
    {{- $_ := required "restoreTest.verify.prometheus.expectedValue is required when restoreTest.verify.mode=prometheus-tsdb" $verify.prometheus.expectedValue -}}
  {{- else if eq $verify.mode "victoria-metrics" -}}
    {{- $_ := required "restoreTest.verify.victoriaMetrics.query is required when restoreTest.verify.mode=victoria-metrics" $verify.victoriaMetrics.query -}}
    {{- $lookback := required "restoreTest.verify.victoriaMetrics.lookback is required when restoreTest.verify.mode=victoria-metrics" $verify.victoriaMetrics.lookback -}}
    {{- if not (regexMatch "^[0-9]+[smhdw]$" $lookback) -}}
      {{- fail (printf "restoreTest.verify.victoriaMetrics.lookback must be a duration like 2h (got %q)" $lookback) -}}
    {{- end -}}
  {{- else if eq $verify.mode "victoria-logs" -}}
    {{- $_ := required "restoreTest.verify.victoriaLogs.query is required when restoreTest.verify.mode=victoria-logs" $verify.victoriaLogs.query -}}
  {{- else if eq $verify.mode "custom" -}}
    {{- include "restic-backup.validatePinnedImage" (dict "label" "restoreTest.verify.custom.image" "image" $verify.custom.image) -}}
    {{- if eq (len (default (list) $verify.custom.command)) 0 -}}
      {{- fail "restoreTest.verify.custom.command is required when restoreTest.verify.mode=custom" -}}
    {{- end -}}
  {{- end -}}

  {{- /* --- 5. Promotion & retention validation --- */ -}}
  {{- $pendingTag := required "retention.pendingTag is required" $retention.pendingTag -}}
  {{- if not (regexMatch "^[A-Za-z0-9._-]+$" $pendingTag) -}}
    {{- fail (printf "retention.pendingTag contains unsupported characters: %q" $pendingTag) -}}
  {{- end -}}
  {{- $tags := default (list) $retention.tags -}}
  {{- if eq (len $tags) 0 -}}
    {{- fail "retention.tags must contain at least one promotion/retention tag" -}}
  {{- end -}}
  {{- range $tag := $tags -}}
    {{- if not (regexMatch "^[A-Za-z0-9._-]+$" $tag) -}}
      {{- fail (printf "retention.tags entry contains unsupported characters: %q" $tag) -}}
    {{- end -}}
    {{- if eq $tag $pendingTag -}}
      {{- fail (printf "retention.tags must not contain retention.pendingTag (%q)" $pendingTag) -}}
    {{- end -}}
  {{- end -}}
  {{- $keepTotal := add (int $retention.keepDaily) (int $retention.keepWeekly) (int $retention.keepMonthly) (int $retention.keepLast) -}}
  {{- if and $retention.pruneEnabled (le $keepTotal 0) -}}
    {{- fail "retention.pruneEnabled=true requires at least one positive keepDaily/keepWeekly/keepMonthly/keepLast value" -}}
  {{- end -}}

  {{- /* --- 6. Retry and deadline bounds --- */ -}}
  {{- if lt (int .Values.backoffLimit) 0 -}}
    {{- fail "backoffLimit must be >= 0" -}}
  {{- end -}}
  {{- if le (int .Values.activeDeadlineSeconds) 0 -}}
    {{- fail "activeDeadlineSeconds must be > 0" -}}
  {{- end -}}
{{- end -}}

{{- /*
  Comma-separated promotion/retention tags (AND filter in restic forget/snapshots).
*/ -}}
{{- define "restic-backup.promoteTagsCsv" -}}
  {{- join "," .Values.retention.tags -}}
{{- end -}}
