# Job retry cleanup

One CronJob scans `batch/v1` Jobs in every namespace, regardless of which controller created them. After a non-indexed Job without a TTL has been `Complete=True` for at least 15 minutes, it can remove **only** that exact Job's `Failed` Pods without termination messages. It leaves the Job, successful Pods, active Pods, and Pods of terminally failed or indexed Jobs alone. Jobs with a TTL (including the current Restic backup Jobs) keep their existing evidence window. Backup data and existing retention settings are untouched.

Kubernetes Job TTL covers both successful and failed Jobs and deletes the whole Job. Kyverno's installed `DeletingPolicy` controller honors resource filters that exclude system namespaces, and deletes by name without a Pod UID precondition. This CronJob uses the Pod UID and resourceVersion in Kubernetes `DeleteOptions`; a moved or replaced Pod is not deleted. It rechecks the controlling Job UID rather than relying on labels or names alone.

## Rollout

1. Merge the paired Live API egress change first. The CronJob ships suspended, with read-only RBAC (`list` Pods, `get` Jobs). No custom controller or node access is required.
2. In an isolated test cluster, confirm the preview selects a failed attempt of a successful Job, but not a failed Job or an active Job. Test delete mode there with the same RBAC change described below. Verify the Job and its successful Pod remain, and the deleted Pod's previously collected logs are still available.
3. In a separate reviewed GitOps change, set `suspend: false` to start **preview only**. Review candidate names across the cluster and verify their owning Jobs and log collection in VictoriaLogs. Deploying this runbook's first PR does not run cleanup.
4. Enable deletion only after verifying that the intended workloads retain any required logs **and Pod-status evidence** (for example eviction reasons and exit codes), including during collector outages. A one-time preview does not establish that guarantee. Activation is a separate reviewed change: add the `delete` verb to the existing Pod rule and append `--delete` to the CronJob command. Do not grant permission to delete Jobs or modify Pods. Update the stage-specific manifest assertions with each rollout change. After activation, watch at least two schedules and verify successful and terminal-failed Jobs and their expected evidence remain.

To stop writes, remove the Pod `delete` verb and re-suspend the CronJob in GitOps. Wait for in-flight runs to finish or stop them under separate approval. Reverting manifests cannot restore deleted Pods; older logs remain available only according to the existing log retention. Do not assume deleting the Application prunes anything.
