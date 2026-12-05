# Repo instructions

Read this file before working in this repository. When delegating, give the agent the repo root and require it to read this file first. Find the owning `app.yml` and the closest current peer on `main`; check rendered names and references when a chart is involved. If peers disagree, use the defaults below for new objects and call out any unresolved naming choice in the PR. Do not normalize existing names as part of unrelated work.

## Ownership and layout

- Infra owns platform Applications, portable resources, and public chart values. Live owns site-specific peers, addresses, hostnames, and storage overlays under `infra/<component>/`. Apps owns workload integrations; Bootstrap owns host setup. Follow [architecture and ownership](docs/architecture.md) before adding or moving a component.
- Prefer upstream chart values, then native Kubernetes or existing operator resources. Add an adapter only for a demonstrated gap. Use Kustomize for an actual transformation, such as a script ConfigMap generator; group authored files by purpose (`credentials.yaml`, `network-policy.yaml`, `rbac.yaml`), not one file per Kubernetes kind.
- Put `app.yml` in the owning numbered phase at a depth selected by `infra.yml`. Keep `kustomization.yaml` in sync for the legacy wrapper and CI. The directory number does not set the sync wave. Keep the existing owner and prune policy unless the change explicitly proposes a handoff.

## Naming defaults for new resources

Use lowercase kebab-case for new authored identities. Use the same component stem where the identity is the same; give a distinct workload a name that says what it does.

| Resource | Preferred naming | Current examples |
| --- | --- | --- |
| Argo Application, dedicated namespace, primary Helm release | `<component>` where each belongs to that component. Shared namespaces keep their own identity. | `grafana`, `victoria-metrics`; `k3s-postgres` deploys into `cloudnative-pg`. |
| Shared chart release | `<component>-<purpose>`. Set explicit chart identity values where supported; release name is not necessarily the resource name. | Release `grafana-web-access` renders Secret `grafana-oidc-proxy`; backup release `victoria-metrics-backup`. |
| Job/CronJob and its dedicated identity | `<component>-<operation>` when distinct from the Application. Reuse the runner stem for its Pod selector, ServiceAccount and dedicated RBAC instead of adding kind suffixes. | `openbao-snapshot`, `shutdown-pod-preview`, `k3s-postgres-manager-provisioner`. |
| NetworkPolicy | `default-deny` for a namespace-wide deny in both directions, `default-deny-ingress` for ingress only; `allow-<workload>-<purpose>` for a scoped grant (omit the purpose for a combined workload policy). API-only egress uses `allow-<workload>-api`, normally in `api-network-policy.yaml`. | `allow-vmagent-ingress`, `allow-victoria-logs-collector-api`, `allow-grafana`. `shutdown-pod-preview-api` is an existing exception, not the default for new API grants. |
| Secret producer and VSO reader | Use a purpose-based `*-provisioner` name for the producer; `*-vso` for new dedicated VSO reader identities. Name the delivered Secret for what it contains, not the controller that writes it. | `k3s-postgres-manager-provisioner`, `backup-validation-vso`, `postgresql-validation-r2`. |
| Restic workload backup and repository | `<workload>-backup` for the CronJob/release; `<workload>-backup-repository` for a new repository claim. | `victoria-metrics-backup` and `victoria-metrics-backup-repository`. |

**Existing identities are contracts.** Preserve namespaces, Helm releases, labels/selectors, Service DNS names, references, Secret/KV paths, and PVC/PV identities. An apparent naming cleanup can create a second object or orphan the old one when pruning is disabled. A rename requires its own reference inventory and migration plan.

## Before review

- API peer changes: read [API network ownership](docs/api-network-ownership.md). Before changing address/port tuples, verify the current Service and EndpointSlices in an authorized read-only check. For files in Live, check its README conventions.
- Credentials: read [credential boundaries](docs/service-credentials.md#credential-resource-boundaries) before selecting writer/reader names or moving their resources.
- Validate the rendered identity and cross-resource references affected by the change. Use the [existing CI entrypoints](tests/README.md); add tests for behavior or meaningful contracts, not duplicate YAML snapshots. Keep implementation, declarations, and live rollout approval separate.
