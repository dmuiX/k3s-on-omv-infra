# Entscheidungen zum Cluster

Hier stehen wesentliche Entscheidungen mit ihrem Warum und öffentlichen Belegen. Ein offener PR ist kein Nachweis für einen Rollout. Offene Fragen sind keine Beschlüsse.

## Ablösung des alten Prometheus-Stacks

**Entscheidung:** Den alten Prometheus- und Alertmanager-Stack durch VictoriaMetrics und VictoriaLogs ersetzen. Grafana wurde danach als zustandslose Dashboard-Instanz für beide ergänzt, ohne eigene PostgreSQL-Datenbank.

**Warum:** Der alte Stack brauchte mehr RAM, Speicher und Pflege als nötig; seine E-Mail-Alerts wurden nicht aktiv genutzt. VictoriaMetrics erhält die PromQL-Schnittstelle für bestehende Verbraucher. Bereits erfasste Workload-Logs bleiben innerhalb der Aufbewahrungsfrist auch nach dem Löschen der Pods auffindbar.

**Belege:**

- [Ursprüngliche Begründung (#304)](https://github.com/dmuiX/k3s-on-omv-infra/issues/304)
- Parallelbetrieb zur Einführung: [PR #307](https://github.com/dmuiX/k3s-on-omv-infra/pull/307), [Commit `aa990e5`](https://github.com/dmuiX/k3s-on-omv-infra/commit/aa990e551f2ddcd4d820ec4b125f0cc19ea26f74)
- Ablösung: [PR #314](https://github.com/dmuiX/k3s-on-omv-infra/pull/314), [Commit `dbe78ef`](https://github.com/dmuiX/k3s-on-omv-infra/commit/dbe78ef92d8f2fdf5ea93bb2fadb55e4be388067)
- Zustandsloses Grafana: [PR #315](https://github.com/dmuiX/k3s-on-omv-infra/pull/315), [Commit `f799641`](https://github.com/dmuiX/k3s-on-omv-infra/commit/f7996419373943d1c0bc479301daf22946d424f3)

## Entscheidungen vom 5. Dezember 2026

### Reste des alten Stacks gezielt aufräumen

**Entscheidung:** Verwaiste Ressourcen einzeln nach Runbook prüfen und entfernen, statt das Pruning für die gesamte Infra-App einzuschalten. Das Runbook nimmt Datenbanken, PVCs, PVs, Backup-Repositories und aktive Restore-Tests aus. Der offene Collector-Fix ist davon getrennt: Er soll es CSI ermöglichen, zwei alte Prometheus-Volumes regulär auszuhängen und zu löschen, nachdem deren Claims bereits entfernt wurden.

**Warum:** Beim Entfernen der alten Argo-CD-Application wurden nicht alle Ressourcen mitgelöscht. Der breite `/var/lib`-Mount des Collectors hielt die CSI-Staging-Mounts dieser beiden Volumes offen. Der Fix entfernt diesen Mount, ohne Logpfade oder Lesepositionen zu ändern oder das Aushängen zu erzwingen.

**Belege:** Runbook [PR #325](https://github.com/dmuiX/k3s-on-omv-infra/pull/325), [Commit `0187fde`](https://github.com/dmuiX/k3s-on-omv-infra/commit/0187fdef18e8df94c12d4841c69ef3735815eeb3) · Collector-Fix [PR #330](https://github.com/dmuiX/k3s-on-omv-infra/pull/330).

### Doppelte Scrapes an der Quelle stoppen

**Entscheidung:** Die Scrape-Konfigurationen im alten Namespace von der Erkennung ausschließen und die entsprechenden Ziele über VictoriaMetrics erfassen. Für Istio ist der Ausschluss gemergt; für API-Server, CoreDNS und Kubelet ist die Umstellung im offenen Folge-PR. Beide PRs lassen historische Samples unverändert; der Umgang mit der früheren Überlappung bleibt offen.

**Warum:** Alte und neue Konfigurationen erfassten dieselben Endpunkte parallel. Der Ausschluss betrifft alte Scrape-Objekte, nicht die Namespaces der Ziel-Workloads. Die Endpunkte wurden abgeglichen und cAdvisor behält seinen 10-Sekunden-Takt. Abfragen für CoreDNS und Kubelet müssen die nativen Labels verwenden.

**Belege:** Istio [PR #324](https://github.com/dmuiX/k3s-on-omv-infra/pull/324), [Commit `265ed4e`](https://github.com/dmuiX/k3s-on-omv-infra/commit/265ed4e6b8945fd4874f15b72839424fb6503ad0) · API-Server, CoreDNS und Kubelet [PR #327](https://github.com/dmuiX/k3s-on-omv-infra/pull/327).

### Metrikzugriff nur dort ändern, wo er scheitert

**Entscheidung:** In den offenen Fixes nur den nativen API-Server-Scrape auf 32 MiB anheben und nur dem bestehenden `vmagent`-Peer den HBONE-Transport zum OpenBao-Metriklistener erlauben. Das globale Scrape-Limit sowie der Zugang zu OpenBao-API und Raft bleiben unverändert.

**Warum:** Das alte Größenlimit war für eine API-Server-Antwort zu klein. Eine Begrenzung an der Quelle hätte Details in Histogrammen zusammengefasst; das gezielte Limit erhält Metriken und Labels. OpenBao-Metriken scheiterten dagegen am Mesh-Transport, nicht an fehlenden Zugangsdaten. Die API-Server-Korrektur behebt keinen zu großen Kubelet-Scrape.

**Belege:** API-Server [PR #331](https://github.com/dmuiX/k3s-on-omv-infra/pull/331) · OpenBao [PR #329](https://github.com/dmuiX/k3s-on-omv-infra/pull/329).

### Endgültige Job-Fehler und Fehlversuche getrennt behandeln

**Entscheidung:** Der Grafana-Zähler zählt wie die zugehörige Tabelle nur endgültig fehlgeschlagene Jobs. Für Fehlversuche ist ein zentraler Cleanup vorgesehen: Kandidaten sind fehlgeschlagene Pods von später erfolgreichen Jobs, sofern die Jobs keine TTL haben und die übrigen Schutzbedingungen erfüllt sind. Jobs selbst werden nie gelöscht. Der offene PR liefert den CronJob zunächst suspendiert und ohne Löschrechte aus. Vorschau und Löschbetrieb werden separat freigegeben.

**Warum:** Ein erfolgreicher Retry ist kein endgültiger Fehlschlag. Wiederholte Fehlversuche sind aber ein Signal. Vor der Freigabe zur Pod-Löschung müssen Exit-Code, Terminierungsgrund und Kubernetes-Events in VictoriaLogs auch ohne Pod auffindbar sein. Der Nachweis muss auch Collector-Ausfälle abdecken. Weder eine erfolgreiche Vorschau noch die konfigurierten 30 Tage Aufbewahrung belegen, dass die Daten ankommen.

**Noch offen:** Wie Pod-Status und Events erfasst werden, ob die Zustellung bestätigt werden muss und welche Wartezeit vor der Löschung gilt.

**Belege:** Grafana [PR #323](https://github.com/dmuiX/k3s-on-omv-infra/pull/323), [Commit `768c332`](https://github.com/dmuiX/k3s-on-omv-infra/commit/768c332550f1f9bb539debff15b7026d4cdcdd1e) · Cleanup [PR #326](https://github.com/dmuiX/k3s-on-omv-infra/pull/326) · Diagnose [Issue #337](https://github.com/dmuiX/k3s-on-omv-infra/issues/337).

### Backups verständlich benennen und Restore-Tests isoliert halten

**Entscheidung:** Neue Ressourcen nach ihrer Aufgabe benennen, Ausnahmen besprechen und bestehende Namen nicht nebenbei ändern. Ein eigener ServiceAccount folgt seinem Workload; bei einer dedizierten Rolle mit genau einem Binding und einem Empfänger stimmen Rollen- und Binding-Name überein. Der Namensentwurf hält auch die Standards für NetworkPolicies, VSO und Restic fest.

Die Entwürfe trennen zwei Migrationen: zuerst `openbao-raft-backup` und `postgresql-backup-restore-test` als neue CronJob-Namen, ohne ServiceAccounts oder RBAC umzubenennen. Die alten Zeitpläne werden dafür angehalten und laufende Jobs abgewartet. Danach übernimmt der Namespace-PR den neuen CronJob-Namen von `main` und sieht `cloudnative-pg-restore-test` als eigenen Test-Namespace vor. Der Restore-Zeitplan dort bleibt bis zur Übergabe und Prüfung des bestehenden Backup-Mirrors suspendiert. Die Retention wird erst nach einem erfolgreichen planmäßigen Restore im neuen Namespace wieder aktiviert.

**Warum:** Im Namen soll sichtbar sein, ob ein Job ein Backup schreibt oder einen Restore testet. Der Test-Namespace ist eine Berechtigungsgrenze: Der Test darf dort temporäre Datenbank- und Speicherressourcen anlegen und entfernen, ohne Schreibrechte im Produktions-Namespace zu bekommen. Backup-Ziele ändern sich nicht.

**Belege:** Namensregeln [PR #328](https://github.com/dmuiX/k3s-on-omv-infra/pull/328) · CronJob-Namen [PR #332](https://github.com/dmuiX/k3s-on-omv-infra/pull/332) · Namespace [PR #333](https://github.com/dmuiX/k3s-on-omv-infra/pull/333).

### Nur die tatsächlich geprüfte Restore-Abdeckung versprechen

**Entscheidung:** Die Recovery-Doku soll die tatsächlichen Prüfungen nennen: Restore zum Zielzeitpunkt, Lesbarkeit der Radar-Datenbank und Katalogeinträge abgeschlossener Basisbackups im Spiegel. Die Status-Lease enthält das Ergebnis, drei Prüfflags und den Zeitpunkt der Erneuerung. Der offene Doku-PR ändert den Test selbst nicht.

**Warum:** Der Validator prüft die Grafana-Datenbank nicht und hinterlegt weder Backup-ID noch WAL-Segmente in der Lease. Ein früher Fehler kann die vorige Erfolgs-Lease stehen lassen; das bleibt ein separater Codepunkt.

**Beleg:** [PR #336](https://github.com/dmuiX/k3s-on-omv-infra/pull/336).

### CI-Korrekturen von Cluster-Rollouts trennen

**Entscheidung:** Veraltete Prometheus-Admission-Fälle aus der CI entfernen, die Prüfungen aktiver Workloads aber beibehalten. Den CI-Fix separat und vor den Backup-Rollouts liefern. Ein weiterer offener PR entfernt den veralteten Cross-Repo-Prüfer `verify-contracts.rb`; die aktiven Python-Suiten bleiben bestehen.

**Warum:** Der Admission-Test versuchte, die Konfiguration des entfernten Stacks aus dem Repository zu laden, und brach bereits auf `main` ab. Beim Ruby-Prüfer waren die Inventare veraltet. CI prüfte nur seine Syntax; mit der Entfernung entfällt die Abdeckung, die es nur bei der Offline-Ausführung gab.

**Belege:** Admission [PR #334](https://github.com/dmuiX/k3s-on-omv-infra/pull/334), [Commit `282128c`](https://github.com/dmuiX/k3s-on-omv-infra/commit/282128cf60fed7b591c1799d4f6a02198bb90541) · Ruby-Prüfer [PR #335](https://github.com/dmuiX/k3s-on-omv-infra/pull/335).

## Entscheidungen vom 6. Dezember 2026

### Project-Bot-RSS-Zeitplan deklarativ über Helm steuern

**Entscheidung:** Den RSS-Scan-Zeitplan von `project-bot` optional beim Pod-Start über Deployment-Konfiguration überschreiben und im Dashboard als schreibgeschützt sperren, statt nur einmalig per `customConfig.schedulesJson` zu seeden. App-Unterstützung und strukturierte Helm-Chart-Values (`rssSchedule` inkl. Konflikt-Guard) sind gemergt; die Aktivierung im Cluster-Rollout folgt separat. Bestehende Workflow-Schritte und Ausführungshistorie bleiben beim Übernehmen der Schedule-ID erhalten.

**Warum:** Der bisherige Init-Seed griff nur bei leerem PVC, sodass spätere Zeitplan-Änderungen über Helm wirkungslos blieben. Mit dem deklarativen Override steuert GitOps Takt, Zeitzone und Aktivierung reproduzierbar ohne Image-Neubau, während manuelle Läufe und Historie im Dashboard nutzbar bleiben.

**Belege:** App-Logik [project-bot PR #58](https://github.com/dmuiX/project-bot/pull/58), [Commit `72d1165`](https://github.com/dmuiX/project-bot/commit/72d11658ba6cda1988bcc9d0437646258ec2f2d2) · Helm-Values [project-bot PR #59](https://github.com/dmuiX/project-bot/pull/59), [Commit `32fad89`](https://github.com/dmuiX/project-bot/commit/32fad89b88a9bebc3ac67975c980d242e0b17eb8) · Chart-Guards [project-bot PR #61](https://github.com/dmuiX/project-bot/pull/61), [Commit `b52b92b`](https://github.com/dmuiX/project-bot/commit/b52b92bd0f40e26e27a9f2f66dc923df08743084).

### Konsistente App-Snapshots für Project-Bot statt Live-PVC-Kopie

**Entscheidung:** Für die spätere Anbindung von `project-bot` an `charts/restic-backup` stellt die App selbst einen zeitlich begrenzten Write-Pause-Snapshot (`POST /api/v1/backup/capture`) sowie ein Restore-Prüfkommando (`backup_capture.py verify`) bereit, statt das laufende PVC direkt zu sichern oder den Pod per `kubectl scale` anzuhalten. Die App-Umsetzung ist gemergt; das Cluster-Onboarding über `charts/restic-backup` folgt danach.

**Warum:** `project-bot` schreibt Zustand verteilt über mehrere Dateien (`projects/*.md` und `data/*.json`) ohne transaktionale Datenbank. Ein direktes PVC-Backup während eines laufenden RSS-Scans könnte beschädigtes JSON oder Mischzustände sichern. Der App-Snapshot vermeidet Kubernetes-API-Schreibrechte im Backup-CronJob (`automountServiceAccountToken: false`) und liefert gleichzeitig die Stage-2-Restore-Prüfung vor der Snapshot-Promotion.

**Belege:** Anforderung [project-bot Issue #56](https://github.com/dmuiX/project-bot/issues/56) · Umsetzung [project-bot PR #60](https://github.com/dmuiX/project-bot/pull/60), [Commit `a5f2bec`](https://github.com/dmuiX/project-bot/commit/a5f2becb3ba8df2fda8d842fa057f338be1c4b75) · Backup-Muster [Issue #289](https://github.com/dmuiX/k3s-on-omv-infra/issues/289).

### Crossplane-Löschrechte gezielt nur für zustandslose Auth-Rollen und ACL-Policies

**Entscheidung:** Crossplane `deletionPolicy: Delete` ausschließlich auf zustandslosen `AuthBackendRole`- und `Policy`-Ressourcen nutzen (Manifeste, `charts/web-access` Proxy-Credentials und `charts/restic-backup`-Default) und in der OpenBao-Provider-Policy `delete` nur für die expliziten `sys/policies/acl/<name>`- und `auth/kubernetes/role/<name>`-Pfade freigeben. Alle zustandsbehafteten Ressourcen (`Mount`, `Backend`, `Oidc*`, `Group`, Datenbank-Rollen, KV-Secrets) bleiben strikt auf `deletionPolicy: Orphan` und ohne `delete`.

**Warum:** Beim Rückbau ganzer Stacks (wie `kube-prometheus-stack`) blieben bisher verwaiste Kubernetes-Auth-Rollen und ACL-Policies in OpenBao liegen und mussten manuell entfernt werden. Da diese Objekte zustandslos und vollständig aus Git reproduzierbar sind (und Argo CD kein Auto-Prune aktiv hat), ist `Delete` dort sicher — während OIDC-Clients (zufällige `client_id`), Datenbank-Logins und KV-Secrets weiterhin vor versehentlichem Löschen geschützt bleiben.

**Beleg:** [PR #340](https://github.com/dmuiX/k3s-on-omv-infra/pull/340), [Commit `b995d42`](https://github.com/dmuiX/k3s-on-omv-infra/commit/b995d42d414d64ba8c8737eeb0f967bdf93077ef).

### Victoria-Restic-Passwortpfade auf `<app>/restic-password` vereinheitlichen

**Entscheidung:** Die OpenBao-KV-Pfade der Restic-Backup-Passwörter für VictoriaMetrics und VictoriaLogs von `monitoring/victoria-*-restic-password` auf `victoria-metrics/restic-password` bzw. `victoria-logs/restic-password` umstellen (nach vorheriger Kopie der bestehenden Passwörter inkl. `"managed-by": "service-credentials-v1"`).

**Warum:** Alle übrigen `charts/restic-backup`-Nutzer folgen dem Schema `<app>/restic-password`. Mit der Vereinheitlichung entfällt der alte `monitoring/`-Präfix aus Zeiten von `kube-prometheus-stack` vollständig.

**Beleg:** [PR #339](https://github.com/dmuiX/k3s-on-omv-infra/pull/339), [Commit `50cc9d8`](https://github.com/dmuiX/k3s-on-omv-infra/commit/50cc9d89b05c14a926910dc3f8d12bd5d41ff415).

### Kubernetes-Events und Pod-Status per `stdout` in VictoriaLogs sichern und `job-retry-cleanup` aktivieren

**Entscheidung:** Statt `kubernetes-event-exporter` oder direkter HTTP-Writes nach VictoriaLogs streamt ein minimaler Python-Stdlib-Event-Watcher (`Deployment/k8s-event-watcher` im Namespace `job-retry-cleanup`, PSA `restricted`, read-only `events: [list, watch]`) alle Kubernetes-Events als 1-Zeilen-JSON auf `stdout` an den bestehenden `victoria-logs-collector`. `cleanup.py` loggt vor jeder Vorschau/Löschung ebenfalls ein strukturiertes Pod-Status-JSON inkl. lesbarem `message`-Feld (`_msg`). Nach erfolgreicher Live-Ende-zu-Ende-Verifikation in VictoriaLogs ist `CronJob/job-retry-cleanup` mit `--delete` (`*/15 * * * *`, 15 Minuten Grace Period, UID/RV-Preconditions) scharf geschaltet.

**Warum:** Kubernetes verwirft Events nach ca. 1 Stunde und verliert Pod-Status/Exit-Codes beim Löschen von Pods. Der `stdout`-Pfad über den bestehenden Collector vermeidet zusätzliche Egress-/`AuthorizationPolicy`-Ausnahmen und externe Helm-Abhängigkeiten; die 15-Minuten-Wartezeit reicht als Puffer für die Log-Erfassung aus.

**Belege:** [Issue #337](https://github.com/dmuiX/k3s-on-omv-infra/issues/337) · Event-Watcher & Diagnose [PR #344](https://github.com/dmuiX/k3s-on-omv-infra/pull/344), [Commit `545ceff`](https://github.com/dmuiX/k3s-on-omv-infra/commit/545cefff7befc3fa4c9d02657d4c0b2501eebcf8) · Lesbares `_msg` & Aktivierung [PR #347](https://github.com/dmuiX/k3s-on-omv-infra/pull/347), [Commit `f6e73fd`](https://github.com/dmuiX/k3s-on-omv-infra/commit/f6e73fd) · Victoria-Verify-Diagnose [Issue #343](https://github.com/dmuiX/k3s-on-omv-infra/issues/343).

### Backup-CronJob-Rename und Umzug in `cloudnative-pg-restore-test` abgeschlossen

**Entscheidung:** Beide gestuften Backup-Migrationen wurden in der dokumentierten Reihenfolge live durchgeführt: erst die Umbenennung auf `openbao/openbao-raft-backup` und `postgresql-backup-restore-test`, danach der Namespace-Umzug des PostgreSQL-Restore-Tests nach `cloudnative-pg-restore-test` inkl. UID-gesichertem Rebind des bestehenden `Retain`-Mirror-PVs (`postgresql-backup-mirror-validation`). Nach erfolgreichen Live-Testläufen beider neuer Jobs (inkl. frischer `postgresql-restore-status`-Lease mit allen drei Prüfflags) wurde `suspend: true` entfernt, die beiden alten CronJobs gelöscht und Argo-CD-Auto-Sync wieder aktiviert.

**Warum:** Die Namen trennen nun eindeutig zwischen Backup (`openbao-raft-backup`) und Restore-Test (`postgresql-backup-restore-test`), und der isolierte Test-Namespace trennt Berechtigungen sauber von Legacy-Altlasten im alten `backup-validation`-Namespace, ohne Backup-Daten oder den Mirror zu verändern.

**Belege:** CronJob-Rename [PR #332](https://github.com/dmuiX/k3s-on-omv-infra/pull/332), [Commit `af8afa5`](https://github.com/dmuiX/k3s-on-omv-infra/commit/af8afa5) · Namespace-Migration [PR #333](https://github.com/dmuiX/k3s-on-omv-infra/pull/333), [Commit `9f1860f`](https://github.com/dmuiX/k3s-on-omv-infra/commit/9f1860f) · Aktivierung [PR #345](https://github.com/dmuiX/k3s-on-omv-infra/pull/345), [Commit `5bcd145`](https://github.com/dmuiX/k3s-on-omv-infra/commit/5bcd145).

### Keine Kustomize-Zusammenlegung der `resources/`-Ordner bei `openbao-backups` und `k3s-postgres`

**Entscheidung:** Nach vollständigem Audit aller Multi-Source-Applications bleiben die kleinen Script-Ordner (`06-platform/openbao-backups/snapshot` und `07-k3s-postgres/retention`) getrennt von den jeweiligen `resources/`-Ordnern.

**Warum:** Alle übrigen Multi-Source-Apps kombinieren lediglich `resources/` mit wiederverwendbaren Helm-Charts (`charts/web-access`, `charts/openbao-secrets-helper`, `charts/restic-backup`), die zwingend eigene Argo-CD-Sources bleiben. Für nur zwei Apps rechtfertigt das Einsparen je eines `spec.sources`-Blocks nicht die zusätzliche Wartungskomplexität einer `kustomization.yaml` in `resources/` (Pflegepflicht für jede neue YAML-Datei). Gleichzeitig bleiben `snapshot.py` und `retention.py` echte, direkt lint- und testbare Python-Dateien.

**Beleg:** Audit abgeschlossen in [Issue #241](https://github.com/dmuiX/k3s-on-omv-infra/issues/241).

### Explizites Lookback-Fenster (`step=2h`) beim VictoriaMetrics-Backup-Verify

**Entscheidung:** `charts/restic-backup` übergibt beim Stage-2-Verify gegen VictoriaMetrics explizit `step=<lookback>` (`restoreTest.verify.victoriaMetrics.lookback`, Default `2h`, strikt als Duration validiert) an `POST /api/v1/query`.

**Warum:** Ohne `step` nutzt VictoriaMetrics für Instant-Queries ein 5-Minuten-Lookback-Fenster (`now - 5m`). Dauerte Stage 1 (`backup-and-restore`) länger als 5 Minuten (z. B. ~8m44s auf Attempt 1), lag der letzte Sample im Snapshot außerhalb des Fensters und `query=up` lieferte trotz intaktem Backup ein leeres Ergebnis; erst Attempt 2 bestand durch deduplizierte Restic-Chunks.

**Belege:** [Issue #343](https://github.com/dmuiX/k3s-on-omv-infra/issues/343), [PR #348](https://github.com/dmuiX/k3s-on-omv-infra/pull/348), [Commit `12dc593`](https://github.com/dmuiX/k3s-on-omv-infra/commit/12dc593086122b813796d324a16b8d76fad20cab).

### Pull-basiertes, Cosign-verifiziertes Auto-Update für `project-bot` und Härtung aller öffentlichen Repos

**Entscheidung:** `dmuiX/project-bot` stößt nach `docker-publish.yml` und `helm-publish.yml` über ein optionales, inhaltsleeres `workflow_dispatch`-Signal (per Secret hinterlegte Dispatch-URL und minimalem `Actions: write`-PAT, ohne `Contents: write`) den nachgelagerten GitOps-Sync an. Die Empfängerseite verifiziert vor dem automatischen Update selbst die Cosign-OIDC-Signatur (`docker-publish.yml@refs/heads/main`), die Parität zwischen OCI-Helm-Chart (`values.yaml`) und GHCR-Digest sowie die Manifest-Contract-Tests. Ergänzend wurden alle 42 aktiven öffentlichen Repositories einheitlich gehärtet (`approval_policy: all_external_contributors`, `default_workflow_permissions: read`, `can_approve_pull_request_reviews: false`, Secret Scanning + Push Protection sowie Default-Branch-Ruleset `protect-main`).

**Warum:** Ein direkter `git push` aus dem öffentlichen Build-Repository hätte ein `Contents: write`-Token auf das private GitOps-Repository erfordert und bei einer Supply-Chain-Kompromittierung beliebige Cluster-Deployments ermöglicht. Durch den inhaltsleeren Trigger mit Zero-Trust-Prüfung auf Empfängerseite bleibt die Trennung zwischen öffentlichem Build-Repo und privatem GitOps-Repo gewahrt, während Digest-Updates ohne manuellen Eingriff bis zu Argo CD durchlaufen.

**Belege:** Dispatch-Nudge [project-bot PR #63](https://github.com/dmuiX/project-bot/pull/63) (gemergt, Commit `5fbc8ef`) · Concurrency-Fix für `workflow_call` [project-bot PR #64](https://github.com/dmuiX/project-bot/pull/64) (gemergt, Ende-zu-Ende verifiziert mit Chart `0.1.19`).

### Leere SBOMs (`osv-scanner` Exit-Code `128`) bei statischen Container-Images tolerieren

**Entscheidung:** `.github/scripts/image_sbom_scan.py` wertet den `osv-scanner`-Exit-Code `128` nur dann als `0 Findings`, wenn `stderr` explizit `No package sources found` meldet (z. B. bei statischen `busybox`- oder `scratch`-Images ohne OS-/Bibliothekspakete im CycloneDX-SBOM). Unerwartete Exit-`128`-Fehler bleiben weiterhin fail-closed.

**Warum:** Statische Hilfs-Images erzeugen ein valides SBOM mit 0 Paketen, was den PR-Security-Gate zuvor fälschlich blockierte.

**Beleg:** Offener Fix [PR #350](https://github.com/dmuiX/k3s-on-omv-infra/pull/350).

### OpenBao-OIDC und `oauth2-proxy` vollständig durch Authelia HA + Istio `ext_authz` ablösen

**Entscheidung:** Authelia (2 Replicas HA, PostgreSQL + Valkey) ersetzt sowohl OpenBao als OIDC-Provider als auch alle pro-App-`oauth2-proxy`-Deployments. Sechs UIs (Longhorn, VictoriaMetrics, VictoriaLogs, Grafana, OpenCost, Project-Bot) werden zentral am Istio-Gateway per `CUSTOM`-`AuthorizationPolicy` (`ext_authz`) inkl. Header-Stripping, CSRF-Origin-Guard und `Set-Cookie`-Tossing-Schutz (`EnvoyFilter`) abgesichert. Fünf native OIDC-Clients (Audiobookshelf, Radar, SecObserve, Argo CD, OpenBao `auth/oidc`) authentifizieren sich direkt gegen Authelia (`claims_policy` + PBKDF2-SHA512-gehashte Secrets in OpenBao KV). Die zugehörigen Argo-CD- und OpenBao-OIDC-Bindings liegen als nachgelagerte Sync-Waves direkt in `09-authelia`; `charts/web-access` rendert nur noch `HTTPRoute` + `ext_authz`. Beim Clean-Bootstrap ersetzt das Root-Token-Verfahren plus `bao login -method=oidc` für spätere Policy-Updates das bisherige OpenBao-`userpass`- und TOTP-Setup.

**Warum:** OpenBao ist als Secrets-Manager konzipiert, nicht als vollwertiger IdP (keine Passkeys/WebAuthn, keine geteilte Session über mehrere Apps, umständliche Client-ID-Verwaltung ohne `delete`-Fähigkeit in `provider-vault`). Durch Authelia + Gateway-`ext_authz` entfallen sechs separate Proxy-Deployments, sechs Provisioner-Jobs und sämtliche OpenBao-`identity/oidc/*`-Ressourcen bei einheitlichem 2FA-/Passkey-SSO über alle elf Cluster-Dienste.

**Belege:** [Issue #341](https://github.com/dmuiX/k3s-on-omv-infra/issues/341) · Gateway-`ext_authz` & Hardening [PR #366](https://github.com/dmuiX/k3s-on-omv-infra/pull/366) ([Commit `3af5350`](https://github.com/dmuiX/k3s-on-omv-infra/commit/3af5350)), [PR #367](https://github.com/dmuiX/k3s-on-omv-infra/pull/367) ([Commit `b2f00bc`](https://github.com/dmuiX/k3s-on-omv-infra/commit/b2f00bc)) · Authelia-OIDC-Provider [PR #368](https://github.com/dmuiX/k3s-on-omv-infra/pull/368) ([Commit `024df08`](https://github.com/dmuiX/k3s-on-omv-infra/commit/024df08)) · Argo CD & OpenBao `auth/oidc` [PR #369](https://github.com/dmuiX/k3s-on-omv-infra/pull/369) ([Commit `fa17bac`](https://github.com/dmuiX/k3s-on-omv-infra/commit/fa17bac)) · Rückbau & Konsolidierung im offenen Folge-PR.

## Entscheidungen vom 8. Dezember 2026

### Authelia-OIDC-CORS im Istio-Gateway-CSRF-Filter eng freigeben

**Entscheidung:** Der Lua-CSRF-Filter im Istio-Gateway (`00-foundation/istio-gateway/resources/ext-authz-hardening.yaml`) nimmt statt des abgeschalteten OpenBao-OIDC-Pfads gezielt nur noch Authelias Public-SPA-PKCE-Endpunkte (`/api/oidc/token`, `/api/oidc/revocation`, `/api/oidc/userinfo`) auf `authelia.*` vom Same-Origin-Check aus. Alle übrigen mutierenden Endpunkte bleiben strikt same-origin.

**Warum:** Öffentliche SPA-PKCE-Clients (wie SecObserve) müssen den Authorization-Code per Cross-Origin-`POST` an Authelia tauschen; sie nutzen PKCE/Bearer-Tokens plus Authelias eigene CORS-Allowlist statt ambienter Session-Cookies. Zuvor blockte Envoy den Token-Tausch mit `403` und erzeugte eine Login-Schleife.

**Belege:** [PR #380](https://github.com/dmuiX/k3s-on-omv-infra/pull/380), [Commit `5ce4153`](https://github.com/dmuiX/k3s-on-omv-infra/commit/5ce4153).

### Externe VictoriaMetrics-UI-Route entfernen

**Entscheidung:** Die externe `charts/web-access`-Route sowie der `istio-gateway`-Ingress (`NetworkPolicy` und `AuthorizationPolicy`) für `vmsingle` werden entfernt; VictoriaMetrics bleibt ausschließlich cluster-intern für `vmagent`, Backups, OpenCost, Radar und Grafana erreichbar. Die verwaisten Gateway-Objekte wurden im Cluster bereinigt.

**Warum:** Metriken und PromQL-Abfragen laufen im Alltag vollständig über Grafana; eine separate externe UI für `vmsingle` bot keinen Mehrwert und vergrößerte nur die Angriffsfläche.

**Belege:** [PR #381](https://github.com/dmuiX/k3s-on-omv-infra/pull/381), [Commit `532c30b`](https://github.com/dmuiX/k3s-on-omv-infra/commit/532c30b).

### Zentrales Cluster-Portal (`portal`) mit automatischer `HTTPRoute`- und `EndpointSlice`-Discovery sowie `external-routes`

**Entscheidung:** Als zentrale Übersichtsseite läuft ein zustandsloses Dark-Mode-Portal aus schlichten Raw-Manifesten (`joseluisq/static-web-server` aus `scratch` ohne Kubernetes-Token + read-only Python-`route-sync`-Sidecar mit `ClusterRole` auf `httproutes`, `gateways` und `endpointslices`), geschützt über `charts/web-access` (`extAuthz: true`) und als Authelia-Default-Redirect eingerichtet. Externe LAN-Hosts werden gebündelt im Namespace `external-routes` über `charts/web-access`, `EndpointSlice` und `DestinationRule` (`tls.mode: SIMPLE`) angebunden (nur Dienste ohne eigenen Login hinter Authelia `ext_authz`) und im Portal automatisch als eigene Sektion (*Apps* / *Cluster* / *Netzwerk & Hosts*) angezeigt.

**Warum:** Keine doppelte URL-Pflege bei neuen Cluster-Apps, echte Pod-Readiness direkt aus `EndpointSlice`s ohne Öffnung anderer App-`NetworkPolicy`s, minimale Angriffsfläche durch Trennung von statischem Rust-Server und read-only Discovery-Sidecar sowie k3s-unabhängiger Parallelbetrieb des Host-Reverse-Proxys als Fallback.

**Belege:** Plattform-Basis `charts/web-access` in diesem Repository; Portal-Deployment ist im Cluster aktiv, die `external-routes`-Anbindung und 3-Zonen-Aufteilung liegen in offenen PRs der privaten Anwendungs- und Live-Konfigurations-Repositories.
