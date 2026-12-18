# 🏠 K3s on OpenMediaVault — GitOps infrastructure

> **Note (Dec 2026):** Scheduled CI workflows and automated dependency bots are temporarily paused while hardening trust boundaries for AI-assisted CI/CD workflows (see `#415` and `#412`). Second Note: Most of this repo was created by me with the support of an ai agent like codex or agy. 

[![Repository workload contracts](https://github.com/dmuiX/k3s-on-omv-infra/actions/workflows/bootstrap-order.yml/badge.svg?branch=main)](https://github.com/dmuiX/k3s-on-omv-infra/actions/workflows/bootstrap-order.yml)

The public infrastructure layer of my **K3s homelab on Debian and OpenMediaVault**. Argo CD manages the platform stack (Istio Ambient, OpenBao, Authelia HA + Valkey, Crossplane, Longhorn, CloudNativePG, VictoriaMetrics/VictoriaLogs, Grafana, Kyverno, Tetragon, Trivy Operator) with minimal imperative host bootstrap.

Configuration follows a native-first order: upstream Helm chart values first, then native Kubernetes resources and operator CRDs, with small charts only for real API gaps (see [docs/architecture.md](docs/architecture.md)).

[🧱 Architecture](#-architecture) · [🧭 Design decisions](docs/architecture.md) · [📦 Components](#-platform-components) · [📂 Repository layout](#-repository-layout) · [🧪 Validation](#-validation) · [🛡️ Security](#supply-chain-security--ci-scanning) · [📚 Docs](#-operational-documentation)

## 🔗 Repository boundaries

| Repository | Visibility | Responsibility |
| --- | --- | --- |
| **`k3s-on-omv-infra`** (this repo) | Public | Argo CD Applications, public Helm values, platform resources, shared integration charts, and contract tests |
| `k3s-on-omv-bootstrap` | Private | Ansible host/K3s setup, initial Argo CD bootstrap, repo registration, and OpenBao initialization |
| `k3s-on-omv-live` | Private | Site-specific Helm values, hostnames, routes, and cluster-local overlays |
| `k3s-on-omv-apps` | Private | Application definitions and their database, identity, and backup integrations |

## 🧱 Architecture

[![Platform ownership and reconciliation: private Bootstrap prepares K3s and Argo CD; Infra, Live and Apps supply declarative platform and consumer resources.](docs/images/platform-architecture.svg)](docs/images/platform-architecture.svg)

- **Networking:** Istio Ambient + Gateway API replaces packaged Traefik and integrates with K3s Flannel. CoreDNS and ServiceLB stay K3s-owned; Metrics Server is GitOps-managed via official chart.
- **Secrets & Identity:** **OpenBao** provides KV v2, dynamic/static PostgreSQL credentials, and declarative `auth/oidc` admin login (no OpenBao PKI, no `userpass`). **Authelia HA** (2 replicas backed by PostgreSQL + Valkey) serves as the single cluster IdP — protecting 6 web UIs at the Istio Gateway via `ext_authz` (with header-stripping, CSRF origin guard, and `Set-Cookie` tossing protection) and 5 native OIDC clients (Audiobookshelf, Radar, SecObserve, Argo CD, OpenBao). Crossplane (`provider-vault`, 10 active CRDs) manages OpenBao config declaratively; VSO syncs secrets into workloads, and [`charts/openbao-secrets-helper`](charts/openbao-secrets-helper/) provides shared create-once (`cas: 0`) provisioning.

### Backup paths

[![Backup paths: PostgreSQL, OpenBao and etcd use separate native R2 backups and host-side OMV copies; Restic SMB backups stay on OMV.](docs/images/backup-architecture.svg)](docs/images/backup-architecture.svg)

- **PostgreSQL, OpenBao, and etcd** write native backups to Cloudflare R2 with local `rclone copy` mirrors on OMV.
- **VictoriaMetrics/VictoriaLogs online snapshots & workload PVCs** use the reusable [`charts/restic-backup`](charts/restic-backup/) chart: a tokenless 3-stage Pod (`backup-and-restore` → isolated `verify` / `verify-server` sidecar → `promote-and-prune`) writing to per-app SMB/OMV PVCs, with opt-in per-app OpenBao VSO credentials + create-once (`cas: 0`) password provisioning and a default-on `autoInit` Sync-Hook (`restic init` only on empty mountpoints). Legacy K8up has been retired.
- See [docs/backup-contract.md](docs/backup-contract.md) for destinations, retention, and recovery procedures.

## 📦 Platform components

| Area | Components | Role |
| --- | --- | --- |
| Reconciliation | [Argo CD](01-bootstrap/argocd-config/app.yml), [Infra root](infra.yml) | Chart-based self-management with `sync-wave` ordering |
| Networking | [Istio](00-foundation/istio/app.yml), [Gateway](00-foundation/istio-gateway/app.yml) | Ambient mesh (2-replica HA `istiod` with `podAntiAffinity`) and Gateway API |
| Certificates | [cert-manager](00-foundation/cert-manager/app.yml), [issuers](00-foundation/letsencrypt-dns01-issuer/app.yml), [DNS credentials](06-platform/letsencrypt-dns01-credentials/app.yml) | ACME DNS-01 wildcard certificates via Cloudflare |
| Secrets & identity | [OpenBao](04-openbao/app.yml), [Crossplane](02-controllers/crossplane/app.yml), [provider-vault](03-provider-vault/app.yml), [VSO](02-controllers/vault-secrets-operator/app.yml), [Valkey](08-valkey/app.yml), [Authelia](09-authelia/app.yml) | Declarative OpenBao KV/DB/`auth/oidc`, VSO-only secret delivery, and Authelia HA SSO (Gateway `ext_authz` + native OIDC) |
| Block storage | [Longhorn](02-controllers/longhorn/app.yml), [late config](06-platform/longhorn-config/app.yml) | Encrypted storage classes and Authelia `ext_authz`-protected UI via `charts/web-access` |
| Databases | [CloudNativePG](02-controllers/cloudnative-pg/app.yml), [Barman Cloud](02-controllers/barman-cloud/app.yml), [PostgreSQL](07-k3s-postgres/app.yml) | 3-instance HA PostgreSQL 19 with R2 WAL/base backups |
| Backup & restore | [`charts/restic-backup`](charts/restic-backup/), [SMB CSI](02-controllers/csi-driver-smb/app.yml), [OpenBao snapshots](06-platform/openbao-backups/app.yml), [validation](08-backup-validation/app.yml) | Fail-closed exact-ID restore verification, per-app Restic SMB backups, and PostgreSQL restore validation |
| Metrics & observability | [Metrics Server](00-foundation/metrics-server/app.yml), [Prometheus CRDs](01-bootstrap/prometheus-operator-crds/app.yml), [VictoriaMetrics](10-victoria-metrics/app.yml), [VictoriaLogs](11-victoria-logs/app.yml), [Log Collector](12-victoria-logs-collector/app.yml), [Grafana](13-grafana/app.yml) | Resource metrics, VictoriaMetrics (`vmsingle`/`vmagent`), VictoriaLogs + PSA-isolated log collector, and 4 focused Grafana dashboards (`Cluster Logs`, `Homelab Health`, `Jobs & Failures`, `Security & Auth`) |
| Security & policy | [Trivy Operator](02-controllers/trivy-operator/app.yml), [Tetragon](02-controllers/tetragon/app.yml), [Kyverno](02-controllers/kyverno/app.yml) | In-cluster CVE/config scanning, eBPF runtime observability, and image/Cosign admission policies |
| Admission defaults | [Timezone defaults](01-bootstrap/timezone-defaults/app.yml), [resource defaults](01-bootstrap/resource-defaults/app.yml) | Native Kubernetes Mutating/ValidatingAdmissionPolicies |
| Shared integration charts | [`charts/web-access`](charts/web-access/), [`charts/postgres-consumer`](charts/postgres-consumer/), [`charts/restic-backup`](charts/restic-backup/), [`charts/openbao-secrets-helper`](charts/openbao-secrets-helper/) | Reusable Gateway `HTTPRoute` + Istio `ext_authz`, PostgreSQL consumers, Restic backups, and `cas: 0` secret provisioning |

Chart versions live directly in the Application manifests (`app.yml`). Applications combine inline `helm.valuesObject` with private `$live` value files.

## 📂 Repository layout

```text
infra.yml                         Argo CD Infra root
00-foundation/                    Negative-wave core prerequisites (Metrics Server, cert-manager, DNS-01 issuer, Istio, Gateway)
01-bootstrap/                     Argo CD self-management, Prometheus CRDs, and admission defaults
02-controllers/                   Platform operators and storage controllers
03-provider-vault/                Crossplane provider-vault and explicit API allowlist
04-openbao/                       OpenBao HA cluster and access policies
05-provider-vault-connection/     Crossplane provider authentication
06-platform/                      Shared backup credentials and late platform config
07-k3s-postgres/                  CloudNativePG PostgreSQL cluster
08-backup-validation/             Automated restore-validation jobs
08-valkey/                        Valkey session store for Authelia HA
09-authelia/                      Authelia HA IdP (OIDC + Gateway ext_authz) and Argo CD / OpenBao OIDC bindings
10-victoria-metrics/              VictoriaMetrics (vmsingle, vmagent, kube-state-metrics, vmui via web-access, restic-backup)
11-victoria-logs/                 VictoriaLogs single-node store, UI via web-access, and restic-backup
12-victoria-logs-collector/       PSA-isolated VictoriaLogs DaemonSet log collector
13-grafana/                       Stateless Grafana (4 dashboards: Cluster Logs, Homelab Health, Jobs & Failures, Security & Auth)
charts/                           Reusable charts (web-access, postgres-consumer, restic-backup, openbao-secrets-helper)
adapters/                         Small helpers for API gaps
tests/                            Public fixtures, render, binary, and admission tests
docs/                             Architecture decisions, runbooks, and notes
```

Automatic pruning (`automated.prune: true`) is restricted to an explicit allowlist of stateless Applications; all root, CRD, controller, and stateful Applications keep `prune: false` so removed manifests require deliberate cleanup.

## 🧪 Validation

The [Repository workload contracts workflow](.github/workflows/bootstrap-order.yml) runs on non-doc PRs and pushes to `main` (`paths-ignore: ['**.md', 'docs/**']`):

- Downloads pinned binaries (`helm`, `restic`, `argocd`, etc.) and official Helm charts with SHA-256 verification.
- Renders charts and Kustomize overlays with synthetic public values and runs contract, security, network-policy, and binary tests (e.g. real `restic` + Victoria snapshot/script tests for `charts/restic-backup`, real `argocd` Lua health checks).
- Runs native timezone, resource, and RAM-cap admission tests against a disposable network-isolated K3s API (`timezone-admission`, path-filtered on PRs, always run on `main`).
- Checks maintained Python helpers with `black`, `ruff`, and `mypy --strict` alongside the parallel `Security Gate`.

See [tests/README.md](tests/README.md) for local commands and scope details.

## 📚 Operational documentation

- [Architecture & design decisions](docs/architecture.md)
- [Cluster decision log](docs/decisions.md)
- [Reusable Restic backup chart (`charts/restic-backup`)](charts/restic-backup/README.md)
- [Backup destinations & recovery contract](docs/backup-contract.md)
- [Retired Prometheus stack cleanup](docs/prometheus-tsdb-backup-runbook.md#clean-up-retired-resources)
- [Cluster-wide cleanup of failed retry Pods](06-platform/job-retry-cleanup/README.md)
- [PostgreSQL WAL recovery](docs/postgresql-wal-recovery.md)
- [Service credentials & custody](docs/service-credentials.md)
- [Platform contracts](docs/platform-contracts.md) & [Compatibility](COMPATIBILITY.md)
- [Mesh chart evidence](docs/mesh-chart-evidence.md) & [Network policy rollout](docs/network-policy-rollout.md)
- [Small-node placement](docs/small-node-placement.md) & [Resource request profile](docs/resource-request-profile.md)

## Supply-Chain Security & CI Scanning

This repository hosts the centralized reusable [Workflow Security](.github/workflows/workflow-security.yml) gate (auto-tagged with immutable SemVer releases via [`tag-workflow-security.yml`](.github/workflows/tag-workflow-security.yml) for Dependabot-managed consumer pinning):

| Check | Trigger | Scope | Blocks CI? |
| --- | --- | --- | --- |
| **Dependabot Cooldown** | Automated PRs | 3-day cooldown (`cooldown.default-days: 3`) on GitHub Actions updates | Preventive |
| **zizmor & actionlint** | PR & `push` to `main` (non-docs), manual | `.github/workflows/**` (SHA pinning, template injection, permissions, syntax) + SARIF & `zizmor.sarif` artifact | Yes |
| **osv-scanner** | PR & `push` to `main` (non-docs), manual | `tests/requirements-ci.txt` & `.github/workflows/*.yml` against OSV.dev + OpenSSF `MAL-*` | Yes (`fail-on-vuln: true`) |
| **GuardDog** | PR & `push` to `main` (non-docs), manual | Malware heuristics on `tests/requirements-ci.txt` | Yes |
| **Manifest Image SBOM Scan** | PR (non-docs) | Changed digest-pinned container images in YAML/Python files via Trivy CycloneDX + OSV | Yes |
| **Socket Security & GitGuardian** | Every PR & `push` to `main` | Supply-chain risk signals & secret scanning | PR check |

See [docs/supply-chain-security.md](docs/supply-chain-security.md) for scanner details and rationale.
