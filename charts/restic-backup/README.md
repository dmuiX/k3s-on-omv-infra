# `charts/restic-backup`

Reusable Helm chart for fail-closed Restic backups with exact-ID restore verification, promotion, and scoped retention — without K8up CRDs or Kubernetes API privileges (`automountServiceAccountToken: false`).

## Architecture (Single 3-Stage Pod)

Kubernetes enforces fail-closed execution via initContainer ordering inside one Job Pod:

1. **`initContainer: backup-and-restore`** (`docker.io/restic/restic`, digest-pinned):
   - Clears stale (>30m) locks via `restic unlock` (never `--remove-all`, never `--no-lock`), verifies no active locks remain (`restic list locks`), and opens the existing repository as-is (`restic cat config` — never calls `restic init` on error).
   - Captures the source (`direct` PVC mount or `prometheus-tsdb` Admin API snapshot with `EXIT`-trap cleanup and >15m owned stale snapshot cleanup).
   - Runs `restic backup --json` with `retention.pendingTag` (outside retention eligibility) and parses the exact 64-hex `snapshot_id`.
   - Restores **that exact `snapshot_id`** via `restic restore --verify` into `/scratch` and validates `files` (in `files` mode) or stages `/scratch/tsdb` (in `prometheus-tsdb` mode).
2. **`initContainer: verify`** (rendered for `prometheus-tsdb` or `custom` verify modes):
   - Mounted with `/scratch` and `/scripts` only — **zero access** to `/repository`, source PVCs, or `RESTIC_PASSWORD`.
   - In `prometheus-tsdb` mode, boots an isolated loopback Prometheus against `/scratch/tsdb` and verifies actual stored PromQL samples via `promtool`.
3. **`container: promote-and-prune`** (`docker.io/restic/restic`, runs only if stages 1 and 2 exited `0`):
   - Promotes the exact verified snapshot ID via `restic tag --add <retention.tags> --remove <pendingTag>`, resolving and logging both `verified_snapshot_id` and `promoted_snapshot_id`.
   - Runs `restic check`.
   - When `retention.pruneEnabled: true`, runs `restic forget --prune --host <host> --tag <tags> --group-by host` (without `--path`, so legacy archive snapshots and directory snapshots share one retention budget).
   - Post-promotion maintenance failures are reported distinctly from backup/restore failures.

## Running Manually

Both scheduled CronJob runs and ad-hoc manual runs work identically:

```sh
kubectl -n <namespace> create job --from=cronjob/<name> <name>-manual-$(date +%Y%m%d-%H%M%S)
```

## Per-App OpenBao Repository Password (`repository.credentials`)

Set `repository.credentials.enabled: true` to have the chart render a dedicated isolated VSO `ServiceAccount`, `VaultAuth`, OpenBao `Policy`, `AuthBackendRole`, and `VaultStaticSecret` syncing `kv/<kvPath>` into `repository.passwordSecret.name`.

Enable `repository.credentials.provisioner.enabled: true` alongside `charts/openbao-secrets-helper` to seed the per-app Restic password once (`cas: 0`) via an Argo CD `Sync` hook Job without overwriting existing passwords. When migrating an existing repository password into OpenBao manually, include `"managed-by": "service-credentials-v1"` alongside the password key so the provisioner verifies and preserves it.

`repository.autoInit.enabled: true` (enabled by default) runs a create-once Argo CD `Sync` hook Job (`sync-wave: "15"`) that initializes the Restic repository **only** when the repository mountpoint is completely empty (ignoring `lost+found`), verifies `restic cat config` when already initialized, and fails closed if unexpected files exist without a `config` file. The scheduled CronJob itself remains strictly fail-closed and never runs `restic init`.

## Rollout Status (Prometheus TSDB)

Prometheus TSDB backups (`09-kube-prometheus-stack/app.yml`, `CronJob/prometheus-tsdb-backup`) completed all three rollout stages (#290, #291, #292) and passed live end-to-end verification (TSDB snapshot capture, deduplicated backup, full restore + `--verify`, isolated PromQL sample query, tag promotion, `restic check`, and scoped `restic forget --prune`). Legacy K8up Prometheus pipeline manifests have been retired.
