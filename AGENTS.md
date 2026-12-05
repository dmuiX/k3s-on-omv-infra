# Repo instructions

Read this file before working in this repository. When delegating, give the agent the repo root and require it to read this file first. Find the owning `app.yml` and the closest current peer on `main`; check rendered names and references when a chart is involved. Use the defaults below for new objects. Discuss departures from them before implementing them; do not normalize existing names as part of unrelated work.

## Ownership and layout

- Infra owns platform Applications, portable resources, and public chart values. Live owns site-specific peers, addresses, hostnames, and storage overlays under `infra/<component>/`. Apps owns workload integrations; Bootstrap owns host setup. Follow [architecture and ownership](docs/architecture.md) before adding or moving a component.
- Prefer upstream chart values, then native Kubernetes or existing operator resources. Add an adapter only for a demonstrated gap. Use Kustomize for an actual transformation, such as a script ConfigMap generator; group authored files by purpose (`credentials.yaml`, `network-policy.yaml`, `rbac.yaml`), not one file per Kubernetes kind.
- Put `app.yml` in the owning numbered phase at a depth selected by `infra.yml`. Keep `kustomization.yaml` in sync for the legacy wrapper and CI. The directory number does not set the sync wave. Keep the existing owner and prune policy unless the change explicitly proposes a handoff.

## Naming defaults for new resources

Use lowercase kebab-case for new authored identities. Keep predefined and upstream chart-generated names unless a separately approved integration change requires otherwise.

| Resource | Default for new objects | Example |
| --- | --- | --- |
| Argo Application, primary Helm release | `<component>`. For a shared chart release use `<component>-<purpose>` and set explicit chart identity values where supported. | `grafana`, `grafana-web-access` |
| Namespace | `<component>` for a dedicated namespace. Shared namespaces keep their names; agree on exceptions before implementing them. | `victoria-metrics`; `k3s-postgres` in `cloudnative-pg` |
| Job / CronJob | Name the concrete task. Include the system it acts on when that clarifies the task; do not repeat the namespace just for scoping. Leave generated Job names to the controller. | `encrypted-volume-trim`, `postgresql-backup-restore-test` |
| Dedicated workload ServiceAccount | Use the `metadata.name` of the workload that uses it. Sharing an identity is a separate decision to discuss first; if approved, name it after the common task. | `shutdown-pod-preview` |
| Role / ClusterRole and binding | Name the resource or task and capability: `-reader` for read-only, `-writer` for a bounded write purpose. Name combined lifecycle rights after the task. For a dedicated role, one binding, and one subject, give the binding the same name as its role. `roleRef.name` always references the actual role name. Discuss other cases before choosing names, including shared roles and multiple recipients in one scope. | `restore-validation-source-reader`; `restore-test-lifecycle` for a role and its single binding |
| NetworkPolicy | For namespace-wide baselines, use `default-deny` for both directions or `default-deny-ingress` for ingress only. Use `allow-<workload>-<purpose>` for a scoped grant; omit the purpose for a combined workload policy. API-only egress uses `allow-<workload>-api`, normally in `api-network-policy.yaml`. | `allow-vmagent-ingress`, `allow-victoria-logs-collector-api` |
| Credential provisioner Job | `<component>-<purpose>-provisioner`. | `k3s-postgres-manager-provisioner` |
| Dedicated VSO identity | `<namespace>-<task>-vso` for `VaultAuth`, ServiceAccount, and the OpenBao auth role. Use `<namespace>-vso` when the namespace alone identifies the identity. `vaultAuthRef` references the actual `VaultAuth` name. Discuss any shared identity first. | `victoria-metrics-backup-vso`, `radar-vso` |
| Secret synchronization | For a 1:1 sync, `VaultStaticSecret` or `VaultDynamicSecret` has the same `metadata.name` as its `spec.destination.name`. Name the Secret after what it contains, not with a `-vso` suffix. | `victoria-metrics-backup-password` |
| Restic backup | `<workload>-backup` for the CronJob/release; `<workload>-backup-repository` for the repository PVC. | `victoria-metrics-backup`, `victoria-metrics-backup-repository` |

**Existing identities are contracts.** Keep existing names until a separate, reviewed migration proposes a rename and inventories its references. Keep workload identities unchanged during unrelated renames. Check for stale objects where pruning is disabled; preserve storage bindings and backup destinations rather than provisioning a replacement repository under a new name.

## Before review

- API peer changes: read [API network ownership](docs/api-network-ownership.md). Before changing address/port tuples, verify the current Service and EndpointSlices in an authorized read-only check. For files in Live, check its README conventions.
- Credentials: read [credential boundaries](docs/service-credentials.md#credential-resource-boundaries) before selecting writer/reader names or moving their resources.
- Validate the rendered identity and cross-resource references affected by the change. Use the [existing CI entrypoints](tests/README.md); add tests for behavior or meaningful contracts, not duplicate YAML snapshots. Keep implementation, declarations, and live rollout approval separate.
