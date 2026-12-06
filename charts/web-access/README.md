# web-access

Unified feature-flagged Git-sourced Helm chart for Gateway API `HTTPRoute` and Istio Gateway `ext_authz` (Authelia) protection. Legacy `oauth2-proxy` and OpenBao OIDC templates have been retired.

## Feature Blocks

| Block | Default | Resources Rendered |
| --- | --- | --- |
| `route` | `enabled: true` | Gateway API `HTTPRoute` with explicit `backendRefs` defaults (`group: ""`, `kind: Service`, `weight`) |
| `extAuthz` | `enabled: false` | Gateway-scoped Istio `CUSTOM` `AuthorizationPolicy` (`provider: authelia`) + optional app-side `ingressGuard` (`NetworkPolicy` + Ambient `DENY` `AuthorizationPolicy`) |

## Design Contracts

- **Explicit identity**: `name` and `namespace` are required and never derived from `.Release.Name`.
- **Single Live values file (`web-access-values.yml`)**: Supply `route.hostnames` (and optional route rules/filters) from the private Live repo.
- **Strict fail-closed schema**: `values.schema.json` enforces `additionalProperties: false` and rejects retired `oidc:` / `proxy:` blocks as well as wildcard hostnames combined with `extAuthz.enabled: true`.

## Offline Tests

```sh
helm lint charts/web-access --strict --set 'name=demo,namespace=demo,route.hostnames[0]=demo.example.invalid,route.backend.name=demo,route.backend.port=80'
PYTHONPATH=tests python3 -m unittest test_web_access -v
```
