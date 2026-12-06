"""Offline contract tests for charts/web-access (HTTPRoute + Istio ext_authz)."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any
import unittest

import yaml

INFRA = Path(__file__).resolve().parents[1]
CHART = INFRA / "charts/web-access"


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


class WebAccessChartTests(unittest.TestCase):
    def test_helm_lint_strict_passes_with_route_and_ext_authz(self) -> None:
        values: dict[str, Any] = {
            "name": "sample-ui",
            "namespace": "sample",
            "route": {
                "hostnames": ["sample.example.invalid"],
                "backend": {"name": "sample-ui", "port": 8080},
            },
            "extAuthz": {
                "enabled": True,
                "ingressGuard": {
                    "enabled": True,
                    "upstreamPodSelector": {"app.kubernetes.io/name": "sample-ui"},
                    "upstreamPort": 8080,
                },
            },
        }
        docs = render_docs(values)
        self.assertCountEqual(
            [doc["kind"] for doc in docs],
            [
                "AuthorizationPolicy",
                "NetworkPolicy",
                "AuthorizationPolicy",
                "HTTPRoute",
            ],
        )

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

    def test_missing_required_fields_fail_closed(self) -> None:
        bad_cases: list[tuple[dict[str, Any], str]] = [
            (
                {
                    "name": "demo",
                    "namespace": "demo",
                    "route": {"hostnames": [], "backend": {"name": "demo", "port": 80}},
                },
                "route.hostnames must be non-empty",
            ),
            (
                {
                    "name": "demo",
                    "namespace": "demo",
                    "route": {
                        "hostnames": ["demo.example.invalid"],
                        "backend": {"name": "", "port": 80},
                    },
                },
                "route.backend.name is required",
            ),
            (
                {
                    "name": "demo",
                    "namespace": "demo",
                    "route": {
                        "hostnames": ["*.example.invalid"],
                        "backend": {"name": "demo", "port": 80},
                    },
                    "extAuthz": {"enabled": True},
                },
                "wildcard route.hostnames",
            ),
            (
                {
                    "name": "demo",
                    "namespace": "demo",
                    "route": {
                        "hostnames": ["demo.example.invalid"],
                        "backend": {"name": "demo", "port": 80},
                    },
                    "proxy": {"enabled": True},
                },
                "additional properties 'proxy' not allowed",
            ),
        ]
        for values, expected_msg in bad_cases:
            res = render_chart(values)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(expected_msg, res.stderr)


if __name__ == "__main__":
    unittest.main()
