# Service ownership and GitOps credentials

## Ownership

OpenBao is the secret store, not the owner of every consumer's integration.

| Application | Repository directory | Responsibility |
| --- | --- | --- |
| `cloudnative-pg` | Infra `02-controllers/cloudnative-pg` | PostgreSQL operator, CRDs and webhook |
| `k3s-postgres` | Infra `07-k3s-postgres` | Concrete `k3s-postgres` Cluster, manager login/password, connection, cluster backup and retention |
| `longhorn` | Infra `02-controllers/longhorn` | Storage controller and early storage prerequisites |
| `longhorn-config` | Infra `06-platform/longhorn-config` | Longhorn's OIDC identities, proxy, credentials and route |
| `radar` | Apps `radar` | Radar UI, OpenBao identity/client/provider, credential issuance, application database/role, RBAC and Secret consumers |
| `argocd-config` | Infra `01-bootstrap/argocd-config` | Local Argo account definition and Argo application/project read permissions |
| `platform-credentials` | Infra `06-platform/backup-credentials` | Shared platform R2/SMB access, shared K8up repository reader policy and Secret delivery |
| `openbao-config` | Infra `06-platform/openbao-config` | General OpenBao mounts, userpass backend and the shared standard OIDC `profile` scope |

Other consumer-specific OpenBao policies/auth roles live in their owner's `resources/openbao-access.yaml`: OpenBao snapshots, certificate DNS validation, monitoring and backup validation. OpenBao's own PeerAuthentication belongs to the core OpenBao Application. The general provider-vault `Mount` and `Backend` CRDs have Kubernetes scope `Cluster`; their manifests intentionally have no `metadata.namespace`, regardless of the Application's default destination namespace.

Live keeps Longhorn identity/route settings under `infra/longhorn`, Radar's non-secret issuer/callback/route values in `apps/radar/values.yml`, and database retention settings under `infra/k3s-postgres`. Service DNS names, database resources, Kubernetes namespaces, KV paths, Secret names and PVC identities are unchanged. In particular, the manager secret remains at `kv/postgresql/openbao-manager`; renaming an Application is not a secret/data migration.

Audiobookshelf's Application owns its OIDC key, client, provider, administrator assignment and app-specific role scope through the shared `openbao-oidc` chart source. Its PostSync API configurator consumes the existing shared custody helper, without extra Kubernetes RBAC or OIDC provisioning in Ansible. Since ABS requests the standard `profile` scope, the platform owns that global OpenBao scope exactly once as `OidcScope/oidc-profile`; applications reference it instead of declaring conflicting external `profile` objects. Its template supplies only entity name/preferred_username, not administrator permissions or invented email claims. The provider trust-root ACL adds only the exact Audiobookshelf policy/role/OIDC paths and the shared profile path. The reviewed live trust-policy update and state migration remain separate approvals; the new Application's auto-sync stays disabled.

## Required VSO values

VSO consumers share the early operator-owned `required-openbao-value` source
template. See [required-value semantics and rollout ordering](vso-required-values.md).
This changes neither namespace-local authentication nor credential ownership.

## Bootstrap ordering

`longhorn` must provide storage before OpenBao starts. Its later `longhorn-config` Application therefore runs in Infra wave 6, after OpenBao/VSO/provider trust, not in controller wave 2.

After Crossplane provider trust is established, Bootstrap activates the Apps root so Radar's administrator group and generated OIDC client exist before attended group assignment. The shared read-only Git credential has already registered the Apps repository at that point. Complete Infra acceptance and final Radar health remain later gates. The shared `openbao-oidc` chart renders Radar's Apps-owned identity resources using the issuer and callback URLs from Live; plain YAML is not used for cross-repository value interpolation. The Radar namespace is created before namespace-local credential helpers/jobs. Group membership remains externally managed by the attended ceremony.

`k3s-postgres` remains in wave 7. Its narrowly scoped manager-credential producer runs before the VSO Secret consumers and Cluster. Backup/restore validation follows in wave 8 (`08-backup-validation`); observability follows in wave 9 (`09-kube-prometheus-stack`). The early Prometheus CRD installation remains in wave 1 so validation resources do not depend on the later monitoring stack. Full Infra acceptance still checks all consumer Applications through wave 9 after the attended external credentials have been supplied.

## Native mechanisms and narrowly scoped gaps

provider-vault 4.1.0 creates OIDC keys, scopes, assignments, clients and providers. Longhorn's assignment permits only `radar:admin`; each provider explicitly allows only its generated client ID. Dedicated signing keys allow `*` because the installed key schema has no client-ID reference field and the client needs its key to exist first. Radar requests `openid radar`, including the custom username/groups claims.

Radar's OIDC resources run in wave -20, before its database role (-10) and Database (-5), so the attended group assignment cannot wait on the later database/platform credential ceremony. Credential helper, policy, ServiceAccount and namespaced Argo RBAC run in wave -2; the issuance hook runs in -1 before the UI/VSO consumers in wave 0. This avoids waiting for a Secret consumer before its producer runs.

The pinned provider's [connection mapping](https://github.com/upbound/provider-vault/blob/v4.1.0/apis/namespaced/identity/v1alpha1/zz_oidcclient_terraformed.go) exports only `client_secret`; `client_id` is a status field, not a connection-Secret key. VSO therefore reads `identity/oidc/client/radar` with GET into the separate `radar-oidc` application Secret. This uses native [VaultDynamicSecret requestHTTPMethod/refreshAfter](https://github.com/hashicorp/vault-secrets-operator/blob/v1.6.0/api/v1beta1/vaultdynamicsecret_types.go), which explicitly supports non-leased responses. It is not a KV copy or another issuance operation. The VSO policy permits only read of this one client. No `allowStaticCreds` is set because OIDC has no database-style rotation metadata. No automatic rollout targets are set: non-leased VDS syncs report a write on every refresh; after an explicit client rotation, perform a normal Radar rollout to reload environment values. The existing provider connection Secret is retained for Crossplane state continuity; Radar consumes only the VSO-owned Secret.

CloudNativePG's managed roles own the non-superuser `openbao_manager` login and consume the VSO-delivered basic-auth Secret. `CREATEROLE` permits creation/rotation of application roles it administers; the manager cannot create databases, replicate or bypass row security. Application databases/roles remain with Radar and Grafana, not with the operator installation.

PostgreSQL backup and restore-validation R2 Secrets contain one copy of each credential: `access-key-id`, `secret-access-key`, `region`, and `S3_ENDPOINT`. Their CronJobs explicitly map these keys to `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, and `S3_ENDPOINT` through `secretKeyRef`; AWS-named credential aliases are not stored in these Secrets.

VSO delivers secrets but does not generate random values or Argo API tokens. Radar chart 1.17.0 and oauth2-proxy accept existing Secrets; Radar's empty-secret fallback is process-local, not durable custody. Consumer-owned Sync-hook Jobs fill only these gaps:

| Job / namespace | Allowed OpenBao KV data |
| --- | --- |
| `longhorn-proxy-provisioner` / `longhorn` | `longhorn/oidc-proxy`: native client credentials plus random 32-byte cookie key |
| `k3s-postgres-manager-provisioner` / `cloudnative-pg` | `postgresql/openbao-manager`: fixed username plus random password |
| `radar-auth-provisioner` / `radar` (Apps #5) | `radar/auth`: session key; `radar/argocd`: issued account token |
| `grafana-admin-provisioner` / `kube-prometheus-stack` | `monitoring/grafana-admin`: fixed admin login plus random password |

Grafana consumes the separate VSO-owned `grafana-admin` Secret through the native chart's `admin.existingSecret`, including reload sidecars. These are bootstrap credentials, not a declarative reset of the password persisted in PostgreSQL. See [Grafana administrator cutover](grafana-admin.md) for provider-policy prerequisites, the attended one-time stdin CLI reset, safe operator access and rollback. No live reset is performed by the Sync hook.

Each Job has a separate ServiceAccount, audience-bound login role, create-only policy and NetworkPolicy. Longhorn/database producers have no Argo permissions or Argo CLI. The central multi-service Job has been removed. The shared `charts/openbao-secrets-helper` chart (`ConfigMap/openbao-secrets-helper`) provides identical HTTP/CAS/ownership handling in each consumer namespace; it contains no consumer paths, identity decisions, Argo implementation or combined issuer permissions.

## PostgreSQL password rotation grants (proposed)

The `postgres-consumer` chart is the opt-in for OpenBao-managed database passwords. An application adds the chart to its Argo CD sources and sets its login role in `postgresConsumer.username` in its Live values (for example, `apps/radar/values.yml` in Live). Use the same enabled declaration that renders the OpenBao `SecretBackendStaticRole` to select both the target PostgreSQL cluster and the login role. Currently this selects `grafana` and `radar`. Do not grant membership based on database inventory, add a second global list, or require changes to Ansible bootstrap. A database without OpenBao password rotation needs no grant. The existing OpenBao connection `allowedRoles` and provider API policies still enumerate Grafana and Radar. Before promising onboarding from app values alone, resolve those controls from the same trusted declarations; do not replace them with wildcard access.

On PostgreSQL 18, `CREATEROLE` alone does not allow `openbao_manager` to change a different, existing role's password. The rotation statement for an existing login changes only the password and connection limit; setting `NOCREATEDB` would require `CREATEDB` on the manager even if the login already lacks that attribute. PostgreSQL grants admin membership automatically when the manager creates a role, but a restore can contain an existing login without that membership. The required membership is `ADMIN TRUE, INHERIT FALSE, SET FALSE`: allow the manager to administer the selected role, without automatically inheriting its privileges or receiving direct `SET ROLE` access. `ADMIN` itself is a delegation privilege, not a password-only privilege, so the target roles must be explicitly scoped.

[CloudNativePG 1.30.1 membership reconciliation](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.30.1/internal/management/controller/roles/runnable.go) removes memberships of a managed login when they are absent from `inRoles`. `inRoles` is a list of names and [the operator issues a plain `GRANT`](https://github.com/cloudnative-pg/cloudnative-pg/blob/v1.30.1/internal/management/controller/roles/postgres.go) for missing entries. Do not ship an `inRoles`-only change: the auto-synced production Application could grant default membership privileges without enabling password rotation. Likewise, `postInitSQL` only covers empty clusters, not recovery from a backup or an existing database.

The implementation must reconcile the exact grants from the consumer declarations after the target PostgreSQL primary is available and before OpenBao configures the static role. It must adopt an existing login without changing its password or ownership, or create the missing unprivileged role without waiting for OpenBao to create it. Keep application workloads and OpenBao unprivileged; the database-side grant writer needs an explicitly scoped trust boundary. The writer and CloudNativePG must not disagree about membership ownership. Do not open remote `postgres` access or recreate databases or login roles to work around missing rights.

The draft implementation at `07-k3s-postgres/tools/render_rotation_grants.py` consumes trusted `helm template` output for one cluster. A platform/database maintainer must approve each cluster, database and login binding in the app's tracked Git declaration, including existing logins whose databases have not yet been created. Render only reviewed inputs at pinned revisions. Keep each consumer in its own render file; the static role and its Database are matched only within that file. Include additional files for non-rotated databases so overlaps are checked across all declarations. The input must use standalone manifests, not Kubernetes `List` wrappers. Missing selectors, duplicate YAML keys and duplicate resource identities fail before any SQL is emitted. A matching pair alone is not proof of authorization, and a partial input cannot establish exclusive ownership. The tool emits one transaction; it does not contact Kubernetes or PostgreSQL or read passwords. To review a render for an isolated cluster:

```bash
python3 07-k3s-postgres/tools/render_rotation_grants.py \
  --namespace cloudnative-pg --cluster k3s-postgres \
  rendered-grafana.yaml rendered-radar.yaml other-databases.yaml
```

The migration requires the restricted manager login to exist. It must run as `postgres` in the `postgres` maintenance database on the verified writable primary, not inside a consumer database. It creates missing app logins without passwords and preserves existing app login passwords and ownership. It refuses mismatched ownership, privileged targets, and conflicting grants from other grantors. This is an add/update preview: disabling a consumer does not revoke existing membership. Before activation, define how the writer identifies and revokes stale grants that it owns, without touching unrelated memberships. The optional sandbox Sync hook below checks the primary destination. The manager ownership handoff, OpenBao allowlist derivation, rotation readiness gate across production Applications, and real GitOps restore test are still required before any live use. Do not pipe this draft output into production while CloudNativePG still owns the manager's memberships.

### Isolated Argo Sync hook

Use a dedicated Kubernetes and OpenBao sandbox, not merely a separate namespace on the live platform: static roles are cluster-scoped. For a single-instance disposable CNPG Cluster with an existing restricted `openbao_manager` login not managed by CNPG, render the migration as an Argo CD Sync hook. Supply the approved Pod name and UID, Kubernetes Cluster UID and PostgreSQL system identifier:

```bash
python3 07-k3s-postgres/tools/render_rotation_grants.py \
  --namespace "$sandbox_namespace" --cluster "$sandbox_cluster" \
  --argo-hook "$primary_pod" "$cluster_uid" "$primary_pod_uid" "$system_id" \
  rendered-grafana.yaml rendered-radar.yaml other-databases.yaml
```

The hook has no direct Kubernetes Secret API permissions. It limits pod exec to the named primary, checks that current and target primary agree, rejects inline and standalone CNPG management of the manager login, verifies the approved Cluster and Pod identities, and checks the SQL digest before opening a local Unix-socket `psql` session. The transaction checks the PostgreSQL system identifier and writability again and bounds lock and statement waits. The API checks are snapshots, not a failover fence; the sandbox must exclude concurrent Pod replacement or operator changes during execution. The hook never automatically picks a new target. Pod exec is database-admin authority: review the generated Job (including its digest) and inputs together at pinned revisions, use a platform-owned Application in a trusted namespace without app workload creation rights, and remove the binding at retirement. Input matching and a digest do not establish app entitlement.

Include the generated resources and the matching static roles (wave `-10` or later) in a **single isolated Argo Application**, and run a full Sync. The hook's configuration and RBAC are in wave `-12`; the hook is in `-11`. This orders initial creation in that Application only: selective sync skips hooks, and OpenBao can still rotate already-created roles independently. Production Applications do not consume this generated output and no automated credential handoff is performed here.

**Acceptance in an isolated GitOps environment:**

1. Sync into a clean PostgreSQL cluster with two opted-in consumers and one ordinary database. Verify that the manager's membership in each opted-in login has the exact options and that it receives no membership in the ordinary database's login.
2. Restore a backup containing the roles and their data, with one missing membership and one with permissive options from `postgres`. Sync with no manual SQL; require the exact options and verify the restored data. Separately test a conflicting membership from a different grantor: the preview must refuse it and roll back the entire transaction. Test the successful paths using an isolated OpenBao connection, and verify rotation succeeds without inspecting passwords.
3. Reject a consumer declaration targeting a privileged role or another application's login, including when both resources in the unauthorized pair agree; it must not change any memberships. Sync the valid declarations again and wait for a CloudNativePG role reconciliation. Verify the options and app connectivity are unchanged and no extra memberships appeared. Run these rehearsals only against isolated clusters.

Inspect direct membership options without reading any passwords:

```sql
SELECT target.rolname, membership.admin_option,
       membership.inherit_option, membership.set_option
FROM pg_catalog.pg_auth_members AS membership
JOIN pg_catalog.pg_roles AS target ON target.oid = membership.roleid
JOIN pg_catalog.pg_roles AS member ON member.oid = membership.member
WHERE member.rolname = 'openbao_manager'
ORDER BY target.rolname;
```

## Producer retries and diagnostic lifetime

OpenBao snapshots and the PostgreSQL manager, Longhorn proxy and Grafana admin
credential Jobs use native `restartPolicy: OnFailure`: container retries normally
reuse the Pod network namespace/IP rather than creating a fresh Pod for each
process failure. This is bounded by the existing deadlines (snapshot 1800s,
credentials 600s) and backoff limits (snapshot 6, Grafana admin 10, other
Infra credential producers 2). Grafana uses a larger budget because some new
Pods saw repeated HBONE refusals before OpenBao was reachable; the 600-second
deadline still caps the Job.
It does not prove or cure an underlying mesh/network startup race; Pod replacement
can still occur. No custom retry loop is added. Retention and restore-validation
Jobs are excluded because their retry safety has not been demonstrated here.

Snapshot Jobs have `ttlSecondsAfterFinished: 86400` for both success and failure;
the CronJob also keeps at most one successful and one failed Job. This is not a
guaranteed one-day log-retention window: history cleanup can happen sooner.

Credential Jobs remain fixed-name `Sync` hooks, using
`BeforeHookCreation,HookSucceeded`. Argo deletes a successful hook and all its
Pod attempts only after observing success. Failed hooks remain for diagnosis
until the next full sync recreates them; selective sync does not run hooks.
They deliberately have no TTL: a TTL controller could delete a hook before Argo
observes completion after an outage. This uses the supported [Argo CD hook
lifecycle](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-waves/#hook-lifecycle-and-cleanup),
not a regular desired Job whose removal could cause a recreation loop.

Both cleanup mechanisms remove access to Pod logs, including earlier failed
attempts of an eventually successful Job. Capture current and previous-container
logs when needed before cleanup. There is no log collector here: Grafana exposes
metrics, **not these Pod logs**. Existing immutable Job templates are not patched;
credential hooks adopt the policy on a later full sync, snapshots on future
scheduled Jobs. Unrelated old Pods and failed legacy Jobs require separately
approved cleanup after diagnostic capture. No deployment or live test is part
of this change.

The public rendered-workload regression normalizes only these lifecycle changes
and compares complete Job/CronJob specs with their original canonical hashes,
covering deadlines, identities, commands and Secret references. Existing
credential-ownership move hashes cover other objects and are unchanged.

## Credential resource boundaries

Group resources by responsibility, not Kubernetes kind. A provisioner bundle can
contain its Job, ServiceAccount, audience-bound login role, create-only ACL,
script ConfigMap and NetworkPolicy: together these implement one producer.
Reader identities and VSO delivery remain separate from that producer.

- `06-platform/backup-credentials/resources/k8up-repository-access.yaml` owns the shared
  repository reader Policy used by validation and Prometheus backup roles. Its
  external name remains `k8up-validation-vso-read` to preserve provider grants and
  consumers. It belongs to platform credentials (wave 6), not validation (wave 8).
- `07-k3s-postgres/resources/credentials.yaml` owns VSO authentication/delivery.
  `openbao-database-connection.yaml` separately owns the database-engine connection;
  its Kubernetes/external identity, selectors and provider reference are unchanged.
- Each producer uses its canonical name consistently across Jobs, accounts,
  policies, auth roles, audiences, ConfigMaps, script login/volume references and
  network selectors. Longhorn uses `longhorn-proxy-provisioner`; PostgreSQL uses
  `k3s-postgres-manager-provisioner`; corresponding Grafana/Radar names live in
  their existing PRs. Bootstrap #64 updates the exact management grants; its
  attended approval must precede reconciliation. KV paths, destination Secrets,
  ACL capabilities and credential data stay unchanged.
- Grafana's corresponding layout/name changes belong to Infra #66; shared VSO
  connection ownership belongs to #70; Radar's rename belongs to Apps #5. This
  change does not duplicate those implementation scopes or depend on their merge.

For an existing deployment, resource movement is an attended GitOps handoff.
Pause competing affected reconcilers before transferring the shared Policy's
tracking owner from `backup-validation` to `platform-credentials`. Adopt the same
object and external identity; do not delete/recreate the Policy, remove finalizers
or bulk-prune. Verify exactly one desired owner and both backup-role references
before resuming reconciliation. Moving the database connection within its existing
Application does not transfer ownership and must not recreate its object.

Before syncing renamed producers, stop or await old active producer Jobs. If old
writer identities were deployed, pause affected reconcilers and retire old
Crossplane Policy/Role objects through normal Orphan finalization while existing
management grants remain available; do not strip finalizers. Apply the separately
approved canonical management grants before creating the new producer resources.
After successful authentication/custody reuse, separately retire obsolete external
roles/policies, old Kubernetes helper resources and any old RBAC. Old tokens need
expiry/revocation review; no credential data is deleted by this name migration. With
pruning disabled, old Job/ServiceAccount objects may remain: retire them only
after new hooks authenticate successfully and reuse existing custody. Account
for outstanding old tokens; changing a role binding does not revoke them. Retain
all Secrets, KV history, databases and PVCs. Rollback restores names/references
and the previous tracking owner through the same attended process, not deletion.

## Argo account versus Radar integration

Argo declares an enabled, apiKey-only `radar` account through `argocd-cm` and `argocd-rbac-cm` in `argocd`. Token registration is in `argocd-secret`, also in `argocd`. These are Argo's native configuration objects, not a Kubernetes User resource.

Radar owns its credential-issuance Job and the RoleBinding that lets that Job use Argo's supported `argocd --core account generate-token`. It does not sign JWTs itself or copy the admin password. Core mode needs namespace informers, so this privileged issuer can read/watch Argo Secrets/configuration but update only `argocd-secret`; it has no cluster-wide RBAC. After issuance it checks acceptance by the real Argo server with certificate-verified TLS. The Radar application receives only the resulting account token through OpenBao/VSO.

## Safety and validation

CAS-0 writes, create-without-update ACLs, read-back verification and ownership checks preserve existing values. Deleted entries with retained history and foreign/malformed entries fail closed. The existing `managed-by: service-credentials-v1` marker and stable Argo token ID are deliberately retained for compatibility with values created before the ownership split. No root token or human password enters these Jobs; CLI responses are withheld and scratch data is memory-backed. Retries reuse custody or revoke only their own uncustodied orphan Argo token. Existing custody with a missing/revoked token fails rather than silently rotating it.

The PostgreSQL plugin splits SQL strings on semicolons unless they encode a JSON array; the existing JSON-wrapped role rotation blocks are retained. Privileged roles are rejected. Targeted Ambient/HBONE rules and the CNPG HTTPS-webhook port exception are unchanged.

Tests cover consumer ownership, namespace/sync-wave ordering, stable Cluster identity, create-only ACLs, cross-consumer denial, first/resumed custody, foreign/tombstoned entries, and real OpenBao OIDC code/PKCE exchanges with provider/group rejection. Full offline validation uses `OPENBAO_TEST_BINARY=/path/to/verified/bao tests/run-offline-tests.sh`. Offline passes do not prove live convergence or human/external-credential acceptance.

Native evidence: [Radar values](https://github.com/skyhook-io/radar/blob/v1.17.0/deploy/helm/radar/values.yaml), [Argo account API](https://github.com/argoproj/argo-cd/blob/v3.5.5/server/account/account.go), [core mode](https://github.com/argoproj/argo-cd/blob/v3.5.5/cmd/argocd/commands/headless/headless.go), [CNPG managed roles](https://cloudnative-pg.io/docs/1.28/declarative_role_management/), installed provider-vault CRDs, and [OpenBao OIDC](https://github.com/openbao/openbao/blob/v2.7.1/internal/vault/identity/store_oidc_provider.go).

## Existing-cluster cutover is a separate operation

Do not treat this ownership change as an unattended rename. Legacy `postgresql`, `tls-certificates` and `letsencrypt-dns01` Applications and the central issuer may still exist; automated pruning is disabled, so Git deletion does not remove them. Publishing the new paths without updating existing child sources can produce comparison/sync errors even while the parent is paused.

1. Quiesce the Infra root and affected old Application synchronizations; retain their configuration for rollback. Stop the legacy `openbao/service-credentials` Job before enabling replacement issuers. Do not run old/new credential issuers concurrently.
2. Follow the staged direct-root migration in `infra-root-migration.md`: publish private values and shared charts before consumer references, align Bootstrap, and explicitly accept the public Infra root source. Retain the legacy Live wrapper until that cutover is accepted; it is not the target architecture. Bootstrap validates ownership/source paths before applying its owned root. Update the existing `openbao-config` specification so it no longer manages consumer resources.
3. Transfer unchanged resources to the new consumer Applications, confirming each tracking owner and source revision. Transfer the former `radar-config` resources to the Apps-owned `radar` Application without changing their external OpenBao identities. Create `k3s-postgres` with its original Cluster/Secret/backup identities. Disable the old `postgresql` and `radar-config` reconcilers during adoption.
4. Only after verified adoption, remove the old `radar-config`, `postgresql`, `tls-certificates` and `letsencrypt-dns01` Applications **non-cascading**, for example `argocd app delete radar-config --cascade=false`. Never delete the Cluster, namespace, PVCs, database roles or KV entries as part of the rename. Never force-remove finalizers to get a green status.
5. Retire the legacy issuer's ServiceAccount, RoleBinding, Job and its narrowly named OpenBao policy/login role using an authorized administrator; account for any still-valid short-lived issuer tokens. Verify old ownership is gone before resuming automated reconciliation and final acceptance.

For Radar, also remove the former Bootstrap-owned `auth.oidc.clientID` Helm parameter and its root `ignoreDifferences` entry during the controlled cutover. The new values use only the VSO Secret reference and argument expansion; no generated client ID should remain in the Application specification. Confirm that the `radar-oidc` Secret is VSO-owned and that the provider's retained `radar-oidc-client` connection Secret has not been adopted by VSO. These two controllers must never write the same Secret.

This source reorganization itself does not perform that live cutover or update a live root policy.

### Preserve external auth objects during ownership transfer

Consumer `Policy` and `AuthBackendRole` resources use native Crossplane
`deletionPolicy: Orphan`, consistent with the provider's deliberately absent
OpenBao delete permission. The installed CRD exposes this supported lifecycle
field. An owner/path migration must not destroy working login roles or ACLs.

If a previous prune already marked an owned managed resource for deletion,
verify its UID, external identity and provider reference, then change only its
`spec.deletionPolicy` to `Orphan`. Let Crossplane complete its normal finalization;
never patch away finalizers. Recreate/adopt the same external object through the
consumer's Git manifest and require fresh Ready/Synced status. Preserve the
existing policy body, service-account bindings, namespace, audience and KV data.
Legacy issuer permissions remain a separately reviewed administrator cleanup,
not a reason to grant broad delete access to the provider.

Critical Mount/Backend resources additionally declare `crossplane.io/external-name`
with the verified existing backend path (`kv`, `database`, `userpass`). Orphaning
preserves the external engine; that external-name annotation tells the new
management object to import it rather than attempting an enable/create request.
Do not delete an existing engine to resolve a `path is already in use` response.

### Runtime consumer checks

OAuth2 Proxy 7.15.5 decodes cookie keys using URL-safe Base64
([native decoder](https://github.com/oauth2-proxy/oauth2-proxy/blob/v7.15.5/pkg/encryption/utils.go)).
The retained KV contract uses standard Base64. VSO changes only the alphabet in
the delivered value, preserving all 32 key bytes and never rotating the KV entry.
A native Go/Sprig template render tests a fixture containing both `+` and `/`.

Radar's pinned native Argo CLI is 250176085 bytes. Its non-secret `/tools` copy
uses disk-backed ephemeral storage; a memory-backed volume charged that copy to
the 128Mi init-container cgroup and caused OOM kills. Temporary credentials under
`/work` remain memory-backed. Normal Argo hook replacement retries failed
short-lived Jobs; it must not delete PVCs, databases, backends or credential data.

A representation-only Helm source change can leave a child Synced/Healthy while
its last successful operation still records the old values-file source. Request
a normal full native Argo sync of that child to record adoption; do not loosen
its current-source/operation acceptance checks or manually change health status.

### OpenBao dedicated metrics listener

OpenBao 2.7.1 / chart 0.30.4 serves unauthenticated metrics only on internal port
9101; API port 8200 disables metrics even for authenticated callers. Native
`server.extraPorts`, `server.service.extraPorts` and
`serverTelemetry.serviceMonitor.port: metrics` introduce the complete metrics
setup in Infra #71. The #65/#66 baseline contains no OpenBao metrics activation
or metrics-token resources, so no intermediate token design needs deployment.
The follow-up enables 30-second retention and hostname suppression; three-replica
Raft, active-Service discovery and the native PDB remain unchanged.
The metrics handler returns local metrics without forwarding to the leader;
the chart's active selector deliberately preserves the existing HA scrape scope.

`04-openbao/resources/metrics.yaml` now contains only a workload-scoped Istio L4
DENY policy: destination port 9101 rejects every principal except
`cluster.local/ns/kube-prometheus-stack/sa/kube-prometheus-stack-prometheus`.
This ServiceAccount comes from rendering pinned monitoring chart 92.10.1 with
the Live inputs, not from a guessed name. Missing principals (direct plaintext)
also match the negative condition. No waypoint or HTTP path/method policy is
needed. The direct-port NetworkPolicy combines monitoring namespace and
`app.kubernetes.io/name: prometheus` in one peer. Broad shared HBONE ingress on
15008 is retained for API clients, so that NetworkPolicy is not the identity
boundary. There is no external route to 9101.

Follow the mandatory [policy-first metrics cutover](openbao-metrics-rollout.md)
before enabling the listener or retiring existing resources. Offline checks do
not prove live Ambient enrollment, policy propagation or scrape availability.
Current Bootstrap #64 contains Grafana grants only. A fresh listener setup needs
no metrics Policy/AuthBackendRole management grants or token lifecycle. Legacy
cleanup is conditional on verified pre-existing objects; no live cleanup is
automated.

Native evidence: [OpenBao 2.7.1 listener options](https://github.com/openbao/openbao/blob/v2.7.1/website/content/docs/configuration/listener/tcp.mdx),
[listener enforcement](https://github.com/openbao/openbao/blob/v2.7.1/internal/http/metrics.go),
[local unauthenticated handler](https://github.com/openbao/openbao/blob/v2.7.1/internal/http/sys_metrics.go),
[chart 0.30.4](https://github.com/openbao/openbao-helm/tree/openbao-0.30.4/templates),
[Istio L4 attributes](https://istio.io/latest/docs/ambient/usage/l4-policy/),
and [ztunnel 1.31.2 negative/empty-identity matching](https://github.com/istio/ztunnel/blob/1.31.2/src/rbac.rs).
