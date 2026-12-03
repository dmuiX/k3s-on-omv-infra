# `charts/openbao-secrets-helper`

Renders the shared `ConfigMap/openbao-secrets-helper` containing `openbao_secrets_helper.py` for create-once (`cas: 0`) OpenBao KV v2 secret provisioning Jobs.

## Usage in an Argo CD Application

Add this chart as a source in any Application whose provisioning Job mounts `/helper` (`configMap.name: openbao-secrets-helper`):

```yaml
- repoURL: https://github.com/dmuiX/k3s-on-omv-infra.git
  targetRevision: main
  path: charts/openbao-secrets-helper
```

By default, the ConfigMap is rendered into `.Release.Namespace` with `argocd.argoproj.io/sync-wave: "-2"`. Override `name`, `namespace`, or `syncWave` via `helm.valuesObject` if needed.
