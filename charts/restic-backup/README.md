# `charts/restic-backup`

Reusable Helm chart for fail-closed Restic backups with exact-ID restore verification, promotion, and scoped retention — without K8up CRDs or Kubernetes API privileges (`automountServiceAccountToken: false`).

## Architecture (Single 3-Stage Pod)

Kubernetes enforces fail-closed execution via initContainer ordering inside one Job Pod:

1. **`initContainer: backup-and-restore`** (`docker.io/restic/restic`, digest-pinned):
   - Opens the existing repository as-is (`restic cat config` — never calls `restic init` on error).
   - Clears stale (>30m) locks via `restic unlock` (never `--remove-all`, never `--no-lock`).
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
