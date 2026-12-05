# Prometheus snapshot to K8up runbook

> **Retired:** VictoriaMetrics replaced `kube-prometheus-stack`, and K8up was removed. The old backup procedure below is historical reference only. Do not apply those manifests or run old writers against retained repositories.

## Clean up retired resources

The old Argo CD Application lacked a cascading deletion finalizer. Removing the Application did not delete everything it managed. Do not enable pruning on the infra root to clean up these leftovers.

Get separate approval before executing any live deletion. Run the steps in order, one command at a time; stop on error, unexpected references, or pending deletion. Never force-remove a finalizer. Before starting, confirm that no Argo CD Application manages the old stack, that its workloads are gone, that old CronJobs (including `prometheus-tsdb-backup`) are absent or suspended and drained, and that there are no active backup Jobs or remaining clients or routes to its Services. Record the retained PVC/PV bindings for comparison afterward.

1. Remove the admission webhooks that point to the old operator. Verify both are gone before proceeding.

   ```sh
   kubectl --context k3s-on-omv delete \
     mutatingwebhookconfiguration/kube-prometheus-stack-admission \
     validatingwebhookconfiguration/kube-prometheus-stack-admission
   ```

2. Remove only the old Services. Check each has no endpoints and is no longer in use. Separately, verify that no workload or job references the generated `Secret/grafana-db` before retiring `VaultDynamicSecret/grafana-db`. Deleting the VSO resource stops reconciliation and may garbage-collect the generated Secret if it is owned by that resource. It does not delete the database. Do not inspect Secret payloads.

   ```sh
   kubectl --context k3s-on-omv -n kube-prometheus-stack delete \
     service/kube-prometheus-stack-alertmanager service/kube-prometheus-stack-grafana \
     service/kube-prometheus-stack-kube-state-metrics service/kube-prometheus-stack-operator \
     service/kube-prometheus-stack-prometheus
   kubectl --context k3s-on-omv -n kube-prometheus-stack delete vaultdynamicsecret/grafana-db
   ```

3. The two `pod-executor-namespaced` RoleBindings grant nothing after K8up's `ClusterRole/k8up-executor` was removed. On both bindings, confirm `roleRef` still targets that missing ClusterRole and the sole subject is the same namespace's `ServiceAccount/pod-executor`. The active `backup-validation/postgresql-backup-restore-test` CronJob uses `ServiceAccount/backup-validation` and separate RBAC. Leave that CronJob and its RBAC in place.

   ```sh
   kubectl --context k3s-on-omv -n kube-prometheus-stack delete rolebinding/pod-executor-namespaced
   kubectl --context k3s-on-omv -n backup-validation delete rolebinding/pod-executor-namespaced
   ```

4. Confirm VictoriaMetrics uses its own `victoria-metrics-prometheus-node-exporter` Service and scrape in place of the old one. Remove the old ServiceMonitor first, then its converted VMServiceScrape if it remains.

   ```sh
   kubectl --context k3s-on-omv -n node-exporter delete \
     servicemonitor/kube-prometheus-stack-prometheus-node-exporter
   kubectl --context k3s-on-omv -n node-exporter delete \
     vmservicescrape/kube-prometheus-stack-prometheus-node-exporter --ignore-not-found
   ```

Verify the named resources are gone, VictoriaMetrics still scrapes its own node exporter, and the retained PVC/PV bindings are unchanged. Check that the next normally scheduled PostgreSQL restore succeeds; do not launch a manual restore for this cleanup. Review remaining old RBAC, converted scrapes, and configuration separately for ownership and consumers. Do not delete the namespaces, shared monitoring CRDs, the Grafana database, PVCs or PVs, backup credentials, or backup repositories. Keep the old Prometheus TSDB volumes, existing SMB repository claims and backing volumes (`prometheus-k8up-repository` and `prometheus-tsdb-backup-repository`), and the PostgreSQL validation mirror in place.

## Historical backup procedure (do not run)

This workflow backed up only a native Prometheus TSDB snapshot. It must never point K8up at the live Prometheus PVC or copy live block files. K8up 2.16 has no conditional post-backup hook, so source cleanup is deliberately a separate, fail-closed step.

## Preconditions

1. Verify that the pinned multi-architecture `python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e` index still resolves to Linux amd64 and arm64 manifests. The snapshot implementation uses only Python's standard library.
2. Verify the rendered replica-0 PVC name used by `prometheus-tsdb-snapshot`, same-node RWO attachment, admin API reachability, SMB mount permissions, repository locking, and independent custody of the Restic password.
3. Verify `prometheus-k8up-repository` is bound through StorageClass `smb` and maps to retained subdirectory `kube-prometheus-stack/prometheus-k8up-repository` beneath `//192.168.1.5/k3s-cluster` on the mounted backup disk.
4. Use a new UTC run ID for every object below. Never apply these examples with the literal `RUN_ID`.

## 1. Submit one one-shot Backup

Create exactly one uniquely named resource from this template:

```yaml
apiVersion: k8up.io/v1
kind: Backup
metadata:
  name: prometheus-tsdb-RUN_ID
  namespace: kube-prometheus-stack
spec:
  backend:
    repoPasswordSecretRef: {name: prometheus-k8up-repository, key: password}
    local: {mountPath: /repository}
    volumeMounts: [{name: repository, mountPath: /repository}]
  podConfigRef: {name: prometheus-k8up-omv}
  labelSelectors:
    - matchLabels: {platform.k3s-on-omv.io/backup-set: prometheus-tsdb}
  tags: [prometheus-tsdb, prometheus-replica-0]
  activeDeadlineSeconds: 7200
  failedJobsHistoryLimit: 3
  successfulJobsHistoryLimit: 3
```

The selector intentionally matches the `PreBackupPod` and no PVC. The pre-backup command invokes the native snapshot API and streams only the returned snapshot directory to Restic.

## 2. Verify Backup and repository

Do not infer success from `status.finished`. Require the Backup condition `type=Completed`, `status=True`, and `reason=Succeeded`, no failed K8up Job for the run, and a new K8up `Snapshot` record for repository `/repository`.

Then create a uniquely named repository check:

```yaml
apiVersion: k8up.io/v1
kind: Check
metadata:
  name: prometheus-tsdb-check-RUN_ID
  namespace: kube-prometheus-stack
spec:
  backend:
    repoPasswordSecretRef: {name: prometheus-k8up-repository, key: password}
    local: {mountPath: /repository}
    volumeMounts: [{name: repository, mountPath: /repository}]
  podConfigRef: {name: prometheus-k8up-omv}
  activeDeadlineSeconds: 7200
  failedJobsHistoryLimit: 3
  successfulJobsHistoryLimit: 3
```

Require the same `Completed=True`, `reason=Succeeded` condition on the Check. Repository metadata alone is insufficient. The suspended `prometheus-restore-test` template restores with Restic `--verify`, then validates the staged, uncompressed tar on private scratch (48 GiB requested; 20 GiB archive cap, 32,768 members). Before launch, verify free, schedulable strict-local capacity on the eligible monitoring node(s), not total cluster capacity; see the [restore test rollout gates](k8up-restore-tests.md#rollout-and-acceptance). It mounts neither the live TSDB nor any source Pod volume.

The final container starts the pinned Prometheus server against the restored scratch TSDB, with no scrape targets, discovery, rules, or remote endpoints. Once ready, promtool sends an instant API query on loopback at the selected Restic snapshot time rounded down to a whole second. The range selector must return at least one `kube_node_info{node!=""}` sample with value `1` in the preceding 24 hours (including both bounds at TSDB millisecond precision). This tests the application read path against a known metric invariant, **not** an exact timestamp/value comparison against a separately captured source reference. Startup, query errors, or no matching sample fail the test. The server stops on exit and neither server logs nor raw query results are published.

Collect `snapshot_id` and `time` from the Job Pod's `restore` container logs and `stage=read-samples result=PASS` from `verify`; also require Job completion. A successful restore or `validate-archive` exit alone is not a pass. These logs do not require the scratch PVC, but are not a permanent audit store: retain them before Job TTL/Pod cleanup. Do not collect repository contents, sample labels, or credentials.

## 3. Clean up the native snapshot

The pre-backup command writes the strictly validated native snapshot name to `/prometheus/snapshots/.k8up-pending`. If either the Backup or Check gate fails, retain the marker and snapshot for investigation and retry.

Create the following Job with a new run ID while it is suspended. It mounts replica 0's PVC on the same node, validates the marker before constructing the target path, deletes exactly that snapshot directory, and removes the marker last.

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: prometheus-tsdb-cleanup-RUN_ID
  namespace: kube-prometheus-stack
spec:
  suspend: true
  backoffLimit: 0
  activeDeadlineSeconds: 600
  template:
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: 1000, runAsGroup: 2000, fsGroup: 2000, seccompProfile: {type: RuntimeDefault}}
      affinity:
        podAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            - labelSelector: {matchLabels: {statefulset.kubernetes.io/pod-name: prometheus-kube-prometheus-stack-prometheus-0}}
              topologyKey: kubernetes.io/hostname
      containers:
        - name: cleanup
          image: python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
          command: [/usr/local/bin/python, -c]
          args:
            - |
              from pathlib import Path
              import re
              import shutil
              root = Path("/prometheus/snapshots")
              marker = root / ".k8up-pending"
              name = marker.read_text().strip()
              if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]+", name):
                  raise SystemExit("invalid pending snapshot name")
              target = root / name
              if target.parent != root or not target.is_dir() or target.is_symlink():
                  raise SystemExit("pending snapshot target is not a safe directory")
              shutil.rmtree(target)
              marker.unlink()
          resources: {requests: {cpu: 25m, memory: 32Mi}, limits: {cpu: 250m, memory: 128Mi}}
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
          volumeMounts: [{name: prometheus-data, mountPath: /prometheus}]
      volumes:
        - name: prometheus-data
          persistentVolumeClaim: {claimName: prometheus-kube-prometheus-stack-prometheus-db-prometheus-kube-prometheus-stack-prometheus-0}
```

After independently verifying both exact success gates, start only this reviewed Job with `kubectl patch job prometheus-tsdb-cleanup-RUN_ID -n kube-prometheus-stack --type=merge -p '{"spec":{"suspend":false}}'`. Require Job completion and verify both the marker and named snapshot directory are absent. If any gate or cleanup check fails, leave the Job suspended and retain the snapshot. Never place deletion in the `PreBackupPod`, a lifecycle hook, or an unconditional K8up post-backup action.

## 4. Apply retention after success

After verified Backup and Check success (cleanup may remain blocked), create a uniquely named native Prune:

```yaml
apiVersion: k8up.io/v1
kind: Prune
metadata:
  name: prometheus-tsdb-prune-RUN_ID
  namespace: kube-prometheus-stack
spec:
  backend:
    repoPasswordSecretRef: {name: prometheus-k8up-repository, key: password}
    local: {mountPath: /repository}
    volumeMounts: [{name: repository, mountPath: /repository}]
  podConfigRef: {name: prometheus-k8up-omv}
  retention:
    keepDaily: 7
    keepWeekly: 4
    tags: [prometheus-tsdb]
  activeDeadlineSeconds: 7200
  failedJobsHistoryLimit: 3
  successfulJobsHistoryLimit: 3
```

Require `Completed=True`, `reason=Succeeded`. Prune controls Restic retention; it does not authorize deletion of a native Prometheus snapshot.
