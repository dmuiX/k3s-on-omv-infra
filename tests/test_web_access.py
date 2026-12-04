"""Offline contract and equivalence tests for charts/web-access."""

from __future__ import annotations

from collections.abc import Callable
import copy
import http.client
import io
from pathlib import Path
import subprocess
import types
from typing import Any
import unittest
from unittest.mock import patch
import urllib.error

import yaml

INFRA = Path(__file__).resolve().parents[1]
CHART = INFRA / "charts/web-access"
HELPER_CHART = INFRA / "charts/openbao-secrets-helper"
FIXTURE = INFRA / "tests/fixtures/web-access/full-stack-values.yaml"
ISSUER_BASE = "https://openbao.example.invalid:9443/v1/identity/oidc/provider"
BACKCHANNEL_BASE = (
    "http://openbao-active.openbao.svc.cluster.local:8200/v1/identity/oidc/provider"
)


def render_chart(values: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "irrelevant-release", str(CHART), "-f", "-"],
        input=yaml.safe_dump(values),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def render_docs(values: dict[str, Any]) -> list[dict[str, Any]]:
    result = render_chart(values)
    if result.returncode != 0:
        raise AssertionError(
            f"helm template failed ({result.returncode}): {result.stderr}"
        )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def by_kind(docs: list[dict[str, Any]], kind_name: str) -> list[dict[str, Any]]:
    return [doc for doc in docs if doc.get("kind") == kind_name]


def base_full_stack() -> dict[str, Any]:
    loaded = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return dict(loaded)


class WebAccessChartTests(unittest.TestCase):
    def test_helm_lint_strict_passes_with_fixture(self) -> None:
        result = subprocess.run(
            ["helm", "lint", str(CHART), "--strict", "-f", str(FIXTURE)],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_route_only_profile_matches_openbao_shape(self) -> None:
        values: dict[str, Any] = {
            "name": "openbao",
            "namespace": "openbao",
            "route": {
                "hostnames": ["openbao.example.invalid"],
                "backend": {"name": "openbao-active", "port": 8200},
            },
        }
        docs = render_docs(values)
        self.assertEqual([doc["kind"] for doc in docs], ["HTTPRoute"])
        route = docs[0]
        self.assertEqual(route["metadata"]["name"], "openbao")
        self.assertEqual(route["metadata"]["namespace"], "openbao")
        self.assertNotIn("annotations", route["metadata"])
        self.assertEqual(
            route["spec"]["parentRefs"],
            [
                {
                    "group": "gateway.networking.k8s.io",
                    "kind": "Gateway",
                    "name": "istio-gateway",
                    "namespace": "istio-gateway",
                    "sectionName": "https",
                }
            ],
        )
        self.assertEqual(
            route["spec"]["rules"],
            [
                {
                    "backendRefs": [
                        {
                            "group": "",
                            "kind": "Service",
                            "name": "openbao-active",
                            "port": 8200,
                            "weight": 1,
                        }
                    ],
                    "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                }
            ],
        )

    def test_full_stack_derives_conventions_and_shares_oidc_urls(self) -> None:
        docs = render_docs(base_full_stack())
        kinds = [doc["kind"] for doc in docs]
        self.assertCountEqual(
            kinds,
            [
                "HTTPRoute",
                "OidcAssignment",
                "OidcKey",
                "OidcScope",
                "OidcClient",
                "OidcProvider",
                "ConfigMap",
                "Deployment",
                "Service",
                "ServiceAccount",
                "ConfigMap",
                "Job",
                "NetworkPolicy",
                "NetworkPolicy",
                "AuthorizationPolicy",
            ],
        )

        (authz_policy,) = by_kind(docs, "AuthorizationPolicy")
        self.assertEqual(
            authz_policy["metadata"]["name"],
            "example-app-oidc-proxy-gateway-only",
        )
        self.assertEqual(authz_policy["spec"]["action"], "DENY")
        gateway_principal = "cluster.local/ns/istio-gateway/sa/istio-gateway-istio"
        self.assertEqual(
            authz_policy["spec"]["rules"],
            [
                {
                    "from": [{"source": {"notPrincipals": [gateway_principal]}}],
                    "to": [{"operation": {"ports": ["4180"]}}],
                }
            ],
        )

        (route,) = by_kind(docs, "HTTPRoute")
        self.assertEqual(
            route["spec"]["rules"][0]["backendRefs"],
            [
                {
                    "group": "",
                    "kind": "Service",
                    "name": "example-app-oidc-proxy",
                    "port": 80,
                    "weight": 1,
                }
            ],
        )

        (deployment,) = by_kind(docs, "Deployment")
        self.assertEqual(deployment["metadata"]["name"], "example-app-oidc-proxy")
        self.assertEqual(
            deployment["metadata"]["annotations"],
            {"argocd.argoproj.io/sync-wave": "20"},
        )
        pod_spec = deployment["spec"]["template"]["spec"]
        self.assertEqual(
            pod_spec["securityContext"],
            {"seccompProfile": {"type": "RuntimeDefault"}},
        )
        args = pod_spec["containers"][0]["args"]
        self.assertIn("--scope=openid example-app", args)
        self.assertIn("--allowed-group=platform:admin", args)
        self.assertIn("--pass-basic-auth=false", args)
        self.assertIn("--pass-authorization-header=false", args)
        self.assertIn(f"--redeem-url={BACKCHANNEL_BASE}/example-app/token", args)

        configmaps = {cm["metadata"]["name"]: cm for cm in by_kind(docs, "ConfigMap")}
        inputs_cm = configmaps["example-app-oidc-proxy-inputs"]
        self.assertEqual(
            inputs_cm["data"],
            {
                "issuer-url": f"{ISSUER_BASE}/example-app",
                "redirect-url": "https://example-app.example.invalid:9443/oauth2/callback",
            },
        )

        (job,) = by_kind(docs, "Job")
        self.assertEqual(job["metadata"]["name"], "example-app-oidc-provisioner")
        self.assertEqual(
            job["spec"]["template"]["spec"]["serviceAccountName"],
            "example-app-oidc-provisioner",
        )

    def test_proxy_credentials_renders_vso_and_openbao_rbac(self) -> None:
        values = base_full_stack()
        values["proxy"]["credentials"] = True
        docs = render_docs(values)
        self.assertEqual(len(by_kind(docs, "VaultAuth")), 1)
        (vss,) = by_kind(docs, "VaultStaticSecret")
        self.assertEqual(vss["spec"]["path"], "example-app/oidc-proxy")
        self.assertEqual(
            vss["spec"]["destination"]["transformation"]["templates"]["client-id"][
                "text"
            ],
            '{{- template "requiredValue" (dict "key" "client-id" "value" (get .Secrets "client-id")) -}}',
        )
        policies = {p["metadata"]["name"]: p for p in by_kind(docs, "Policy")}
        roles = {r["metadata"]["name"]: r for r in by_kind(docs, "AuthBackendRole")}
        self.assertEqual(
            set(policies),
            {"example-app-oidc-proxy-read", "example-app-oidc-provisioner"},
        )
        self.assertEqual(
            set(roles),
            {"example-app-oidc-proxy", "example-app-oidc-provisioner"},
        )
        self.assertEqual(
            roles["example-app-oidc-provisioner"]["spec"]["forProvider"]["audience"],
            "vault://example-app-oidc-provisioner",
        )

    def test_openbao_secrets_helper_chart_lints_and_renders_source_file(self) -> None:
        lint = subprocess.run(
            ["helm", "lint", str(HELPER_CHART), "--strict"],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        rendered_proc = subprocess.run(
            [
                "helm",
                "template",
                "openbao-secrets-helper",
                str(HELPER_CHART),
                "--namespace",
                "example-ns",
            ],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(rendered_proc.returncode, 0, rendered_proc.stderr)
        (rendered,) = [
            doc for doc in yaml.safe_load_all(rendered_proc.stdout) if doc is not None
        ]
        self.assertEqual(rendered["kind"], "ConfigMap")
        self.assertEqual(rendered["metadata"]["name"], "openbao-secrets-helper")
        self.assertEqual(rendered["metadata"]["namespace"], "example-ns")
        self.assertEqual(
            rendered["metadata"]["annotations"],
            {"argocd.argoproj.io/sync-wave": "-2"},
        )
        source_file = (HELPER_CHART / "files/openbao_secrets_helper.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(rendered["data"], {"openbao_secrets_helper.py": source_file})

        docs = render_docs(base_full_stack())
        (job,) = by_kind(docs, "Job")
        helper_volumes = [
            v["configMap"]["name"]
            for v in job["spec"]["template"]["spec"]["volumes"]
            if v["name"] == "helper"
        ]
        self.assertEqual(helper_volumes, ["openbao-secrets-helper"])

    def test_openbao_secrets_helper_retries_transient_transport_errors(self) -> None:
        source_file = (HELPER_CHART / "files/openbao_secrets_helper.py").read_text(
            encoding="utf-8"
        )
        helper = types.ModuleType("openbao_secrets_helper")
        exec(
            compile(
                source_file,
                "openbao_secrets_helper.py",
                "exec",
            ),
            helper.__dict__,
        )

        class FakeResponse:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> FakeResponse:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        attempts: list[int] = []

        def flaky_urlopen(
            _req: Any, context: Any = None, timeout: int | None = None
        ) -> FakeResponse:
            attempts.append(1)
            if len(attempts) == 1:
                raise ConnectionResetError("connection reset by peer")
            if len(attempts) == 2:
                raise http.client.RemoteDisconnected("remote closed")
            return FakeResponse(b'{"ok": true}')

        sleeps: list[int] = []
        with (
            patch.object(helper.urllib.request, "urlopen", side_effect=flaky_urlopen),
            patch.object(helper.time, "sleep", side_effect=sleeps.append),
        ):
            result = helper.request(helper.BAO, "sys/health", "tok")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleeps, [1, 2])

        sleeps.clear()
        with (
            patch.object(
                helper.urllib.request,
                "urlopen",
                side_effect=ConnectionResetError("still reset"),
            ),
            patch.object(helper.time, "sleep", side_effect=sleeps.append),
            self.assertRaises(helper.Failure),
        ):
            helper.request(helper.BAO, "sys/health", "tok")
        self.assertEqual(sleeps, [1, 2])

        http_calls: list[int] = []

        def fail_404(
            req: Any, context: Any = None, timeout: int | None = None
        ) -> FakeResponse:
            http_calls.append(1)
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", http.client.HTTPMessage(), io.BytesIO()
            )

        with (
            patch.object(helper.urllib.request, "urlopen", side_effect=fail_404),
            self.assertRaises(helper.APIError) as exc_info,
        ):
            helper.request(helper.BAO, "kv/data/missing", "tok")
        self.assertEqual(exc_info.exception.status, 404)
        self.assertEqual(len(http_calls), 1)

    def test_oidc_only_radar_and_audiobookshelf_profiles(self) -> None:
        radar_values: dict[str, Any] = {
            "name": "radar",
            "namespace": "radar",
            "route": {"enabled": False},
            "oidc": {
                "enabled": True,
                "issuerURL": f"{ISSUER_BASE}/radar",
                "redirectURLs": ["https://radar.example.invalid:9443/auth/callback"],
                "groups": [
                    {
                        "name": "platform-admin",
                        "syncWave": "-20",
                        "externalName": "platform:admin",
                    }
                ],
                "assignments": [],
                "key": {"syncWave": "-20"},
                "scopes": [{"name": "radar", "syncWave": "-20"}],
                "client": {
                    "syncWave": "-20",
                    "assignments": ["allow_all"],
                    "connectionSecret": {
                        "name": "radar-oidc-client",
                        "namespace": "radar",
                    },
                },
                "provider": {"syncWave": "-20"},
            },
        }
        radar_docs = render_docs(radar_values)
        self.assertEqual(by_kind(radar_docs, "HTTPRoute"), [])
        self.assertEqual(by_kind(radar_docs, "OidcAssignment"), [])
        (group,) = by_kind(radar_docs, "Group")
        self.assertEqual(group["spec"]["forProvider"]["name"], "platform:admin")
        (client,) = by_kind(radar_docs, "OidcClient")
        self.assertEqual(client["spec"]["forProvider"]["assignments"], ["allow_all"])
        self.assertEqual(
            client["spec"]["writeConnectionSecretToRef"],
            {"name": "radar-oidc-client", "namespace": "radar"},
        )
        self.assertEqual(by_kind(radar_docs, "ConfigMap"), [])

        abs_values: dict[str, Any] = {
            "name": "audiobookshelf",
            "namespace": "audiobookshelf",
            "route": {"enabled": False},
            "oidc": {
                "enabled": True,
                "issuerURL": f"{ISSUER_BASE}/audiobookshelf",
                "redirectURLs": [
                    "https://abs.example.invalid:9443/auth/openid/callback",
                    "https://abs.example.invalid:9443/auth/openid/mobile-redirect",
                ],
                "assignments": [{"name": "audiobookshelf-users", "syncWave": "-30"}],
                "key": {"syncWave": "-30"},
                "scopes": [
                    {
                        "name": "audiobookshelf",
                        "syncWave": "-30",
                        "template": '{"audiobookshelf":["admin"]}',
                    }
                ],
                "client": {
                    "syncWave": "-20",
                    "connectionSecret": {
                        "name": "audiobookshelf-oidc-connection",
                        "namespace": "audiobookshelf",
                    },
                },
                "provider": {
                    "syncWave": "-15",
                    "scopeRefs": ["oidc-profile", "audiobookshelf"],
                },
            },
        }
        abs_docs = render_docs(abs_values)
        (abs_provider,) = by_kind(abs_docs, "OidcProvider")
        self.assertEqual(
            abs_provider["spec"]["forProvider"]["scopesSupportedRefs"],
            [{"name": "oidc-profile"}, {"name": "audiobookshelf"}],
        )
        (abs_client,) = by_kind(abs_docs, "OidcClient")
        self.assertEqual(
            abs_client["spec"]["forProvider"]["assignments"],
            ["audiobookshelf-users"],
        )

    def test_route_sync_wave_timeouts_and_legacy_pass_basic_auth(self) -> None:
        values = base_full_stack()
        values["route"]["syncWave"] = "21"
        values["route"]["timeouts"] = {"request": "0s"}
        values["proxy"]["passBasicAuth"] = True
        values["proxy"]["provisioner"]["name"] = "example-app-provisioner"
        docs = render_docs(values)
        (route,) = by_kind(docs, "HTTPRoute")
        self.assertEqual(
            route["metadata"]["annotations"],
            {"argocd.argoproj.io/sync-wave": "21"},
        )
        self.assertEqual(route["spec"]["rules"][0]["timeouts"], {"request": "0s"})
        (deployment,) = by_kind(docs, "Deployment")
        args = deployment["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertNotIn("--pass-basic-auth=false", args)
        (job,) = by_kind(docs, "Job")
        self.assertEqual(job["metadata"]["name"], "example-app-provisioner")

    def test_invalid_inputs_fail_closed(self) -> None:
        base = base_full_stack()
        cases: list[tuple[str, Callable[[dict[str, Any]], object]]] = [
            ("unknown-root-key", lambda v: v.update(extraKey=True)),
            ("empty-name", lambda v: v.update(name="")),
            ("empty-namespace", lambda v: v.update(namespace="")),
            ("missing-hostnames", lambda v: v["route"].update(hostnames=[])),
            (
                "route-without-backend-or-proxy",
                lambda v: (
                    v["proxy"].update(enabled=False),
                    v["route"].update(backend={"name": "", "port": 80, "weight": 1}),
                ),
            ),
            (
                "http-issuer-url",
                lambda v: v["oidc"].update(
                    issuerURL="http://openbao.example.invalid/v1/identity/oidc/provider/example-app"
                ),
            ),
            (
                "wrong-issuer-path",
                lambda v: v["oidc"].update(issuerURL=f"{ISSUER_BASE}/other"),
            ),
            (
                "empty-redirect-urls",
                lambda v: v["oidc"].update(redirectURLs=[]),
            ),
            (
                "empty-assignments-without-client-assignments",
                lambda v: v["oidc"].update(assignments=[]),
            ),
            (
                "http-backchannel-without-ambient",
                lambda v: v["proxy"].update(
                    ambient=False,
                    openbaoBackchannelURL=f"{BACKCHANNEL_BASE}/example-app",
                ),
            ),
            (
                "invalid-timeout-format",
                lambda v: v["route"].update(timeouts={"request": "forever"}),
            ),
            (
                "invalid-filter-type",
                lambda v: v["route"].update(filters=[{"type": "ExtensionRef"}]),
            ),
        ]
        for label, mutate in cases:
            with self.subTest(case=label):
                candidate = copy.deepcopy(base)
                mutate(candidate)
                result = render_chart(candidate)
                self.assertNotEqual(
                    result.returncode,
                    0,
                    f"Expected failure for {label}, got success",
                )

    def test_public_oidc_client_and_cors_route_filter(self) -> None:
        values: dict[str, Any] = {
            "name": "spa-app",
            "namespace": "spa-app",
            "route": {
                "enabled": True,
                "hostnames": ["spa.example.invalid"],
                "rules": [
                    {
                        "matches": [
                            {
                                "path": {
                                    "type": "PathPrefix",
                                    "value": "/v1/identity/oidc/provider/spa-app",
                                }
                            }
                        ],
                        "filters": [
                            {
                                "type": "CORS",
                                "cors": {
                                    "allowOrigins": [
                                        "https://spa.example.invalid:9443"
                                    ],
                                    "allowMethods": ["GET", "POST", "OPTIONS"],
                                    "allowHeaders": ["Authorization", "Content-Type"],
                                },
                            }
                        ],
                        "backend": {"name": "spa-svc", "port": 8200, "weight": 1},
                    },
                    {
                        "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                        "backend": {"name": "spa-svc", "port": 8200, "weight": 1},
                    },
                ],
            },
            "oidc": {
                "enabled": True,
                "issuerURL": f"{ISSUER_BASE}/spa-app",
                "redirectURLs": ["https://spa.example.invalid:9443/login"],
                "client": {"clientType": "public"},
            },
        }
        docs = render_docs(values)
        (client,) = by_kind(docs, "OidcClient")
        self.assertEqual(client["spec"]["forProvider"]["clientType"], "public")
        (route,) = by_kind(docs, "HTTPRoute")
        self.assertEqual(route["spec"]["rules"][0]["filters"][0]["type"], "CORS")
        self.assertEqual(
            route["spec"]["rules"][0]["filters"][0]["cors"]["allowOrigins"],
            ["https://spa.example.invalid:9443"],
        )

    def test_proxy_network_policy_restricts_ingress_and_egress(self) -> None:
        values = {
            "name": "demo",
            "namespace": "demo-ns",
            "route": {"enabled": False},
            "oidc": {
                "enabled": False,
                "issuerURL": f"{ISSUER_BASE}/demo",
                "redirectURLs": ["https://demo.example.invalid:9443/oauth2/callback"],
            },
            "proxy": {
                "enabled": True,
                "upstream": "http://demo-ui.demo-ns.svc:80",
                "networkPolicy": {
                    "enabled": True,
                    "dnsServiceCIDR": "10.43.0.10/32",
                    "upstreamPodSelector": {"app": "demo-ui"},
                    "upstreamPort": 8000,
                },
            },
        }
        docs = render_docs(values)
        netpols = {d["metadata"]["name"]: d for d in by_kind(docs, "NetworkPolicy")}
        self.assertEqual(
            set(netpols), {"demo-oidc-proxy", "allow-demo-oidc-proxy-openbao"}
        )
        netpol = netpols["demo-oidc-proxy"]
        self.assertEqual(
            netpol["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "-1"
        )
        self.assertEqual(netpol["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertIn(
            {"ipBlock": {"cidr": "10.43.0.10/32"}},
            netpol["spec"]["egress"][0]["to"],
        )
        self.assertEqual(
            netpol["spec"]["egress"][1]["to"][0]["podSelector"]["matchLabels"][
                "openbao-active"
            ],
            "true",
        )
        egress_ports = [
            {p["port"] for p in rule["ports"]} for rule in netpol["spec"]["egress"]
        ]
        self.assertEqual(egress_ports, [{53}, {8200, 15008}, {8000, 15008}])

        openbao_ingress = netpols["allow-demo-oidc-proxy-openbao"]
        self.assertEqual(openbao_ingress["metadata"]["namespace"], "openbao")
        self.assertEqual(openbao_ingress["spec"]["policyTypes"], ["Ingress"])
        self.assertEqual(
            openbao_ingress["spec"]["ingress"][0]["from"],
            [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "demo-ns"}
                    },
                    "podSelector": {
                        "matchLabels": {"app.kubernetes.io/name": "demo-oidc-proxy"}
                    },
                }
            ],
        )
        self.assertEqual(
            {p["port"] for p in openbao_ingress["spec"]["ingress"][0]["ports"]},
            {8200, 15008},
        )


if __name__ == "__main__":
    unittest.main()
