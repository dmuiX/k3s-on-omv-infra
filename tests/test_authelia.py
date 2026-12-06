"""Offline contracts for Authelia HA, Istio ext_authz, and gateway hardening."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
from typing import Any
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
AUTHELIA_DIR = ROOT / "15-authelia"
WEB_ACCESS = ROOT / "charts/web-access"
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


def load_docs(path: Path) -> list[dict[str, Any]]:
    return [
        doc for doc in yaml.safe_load_all(path.read_text()) if isinstance(doc, dict)
    ]


class AutheliaAndExtAuthzContractsTest(unittest.TestCase):
    def test_authelia_application_and_ha_deployment_contracts(self) -> None:
        kustomization = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
        self.assertIn("15-authelia/app.yml", kustomization["resources"])

        app = yaml.safe_load((AUTHELIA_DIR / "app.yml").read_text())
        self.assertEqual(app["metadata"]["name"], "authelia")
        labels = app["spec"]["syncPolicy"]["managedNamespaceMetadata"]["labels"]
        self.assertEqual(labels["istio.io/dataplane-mode"], "ambient")
        self.assertEqual(labels["pod-security.kubernetes.io/enforce"], "restricted")

        docs = load_docs(AUTHELIA_DIR / "resources/authelia.yaml")
        (deploy,) = [d for d in docs if d["kind"] == "Deployment"]
        (pdb,) = [d for d in docs if d["kind"] == "PodDisruptionBudget"]
        self.assertEqual(deploy["spec"]["replicas"], 2)
        self.assertEqual(pdb["spec"]["minAvailable"], 1)

        pod = deploy["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertIs(pod["enableServiceLinks"], False)
        self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(
            pod["securityContext"]["seccompProfile"]["type"], "RuntimeDefault"
        )

        (container,) = pod["containers"]
        self.assertRegex(container["image"], DIGEST_RE)
        self.assertIs(container["securityContext"]["allowPrivilegeEscalation"], False)
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(
            container["securityContext"]["capabilities"]["drop"], ["ALL"]
        )
        env_names = {e["name"] for e in container["env"]}
        self.assertIn("AUTHELIA_STORAGE_POSTGRES_PASSWORD_FILE", env_names)
        self.assertIn("AUTHELIA_SESSION_REDIS_PASSWORD_FILE", env_names)
        self.assertIn("exec", container["readinessProbe"])
        self.assertIn("exec", container["livenessProbe"])

    def test_istio_extension_provider_and_gateway_hardening_filter(self) -> None:
        istio_app = yaml.safe_load((ROOT / "01-bootstrap/istio/app.yml").read_text())
        istiod = next(
            s for s in istio_app["spec"]["sources"] if s.get("chart") == "istiod"
        )
        providers = istiod["helm"]["valuesObject"]["meshConfig"]["extensionProviders"]
        (authelia_ep,) = [p for p in providers if p["name"] == "authelia"]
        http_cfg = authelia_ep["envoyExtAuthzHttp"]
        self.assertEqual(http_cfg["service"], "authelia.authelia.svc.cluster.local")
        self.assertEqual(http_cfg["port"], 9091)
        self.assertEqual(http_cfg["pathPrefix"], "/api/authz/ext-authz/")
        self.assertIn("cookie", http_cfg["includeRequestHeadersInCheck"])
        self.assertIn("remote-user", http_cfg["headersToUpstreamOnAllow"])
        self.assertIn("location", http_cfg["headersToDownstreamOnDeny"])

        (envoy_filter,) = load_docs(
            ROOT / "01-bootstrap/istio-gateway/resources/ext-authz-hardening.yaml"
        )
        self.assertEqual(envoy_filter["kind"], "EnvoyFilter")
        self.assertEqual(envoy_filter["metadata"]["namespace"], "istio-gateway")
        lua = envoy_filter["spec"]["configPatches"][0]["patch"]["value"][
            "typed_config"
        ]["default_source_code"]["inline_string"]
        self.assertIn("authelia_session=", lua)
        self.assertIn("origin_host ~= authority", lua)

    def test_postgres_allowlists_include_authelia(self) -> None:
        conn = yaml.safe_load(
            (
                ROOT / "07-k3s-postgres/resources/openbao-database-connection.yaml"
            ).read_text()
        )
        self.assertIn("authelia", conn["spec"]["forProvider"]["allowedRoles"])

        netpols = load_docs(ROOT / "07-k3s-postgres/resources/network-policy.yaml")
        (allow_pg,) = [
            d for d in netpols if d["metadata"]["name"] == "allow-postgresql"
        ]
        ns_values = allow_pg["spec"]["ingress"][1]["from"][0]["namespaceSelector"][
            "matchExpressions"
        ][0]["values"]
        self.assertIn("authelia", ns_values)

        (authz,) = load_docs(ROOT / "07-k3s-postgres/resources/authorization.yaml")
        principals = authz["spec"]["rules"][0]["from"][0]["source"]["notPrincipals"]
        self.assertIn("cluster.local/ns/authelia/sa/authelia", principals)

    def test_web_access_ext_authz_renders_custom_policy_and_rejects_proxy_overlap(
        self,
    ) -> None:
        values: dict[str, Any] = {
            "name": "sample-ui",
            "namespace": "sample",
            "route": {
                "enabled": True,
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
        proc = subprocess.run(
            ["helm", "template", "sample-web-access", str(WEB_ACCESS), "-f", "-"],
            input=yaml.safe_dump(values),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        docs = [d for d in yaml.safe_load_all(proc.stdout) if isinstance(d, dict)]
        by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}

        custom = by_key["AuthorizationPolicy", "sample-ui-ext-authz"]
        self.assertEqual(custom["metadata"]["namespace"], "istio-gateway")
        self.assertEqual(custom["spec"]["action"], "CUSTOM")
        self.assertEqual(custom["spec"]["provider"]["name"], "authelia")
        self.assertEqual(
            custom["spec"]["rules"][0]["to"][0]["operation"]["hosts"],
            ["sample.example.invalid"],
        )

        guard = by_key["AuthorizationPolicy", "sample-ui-gateway-only"]
        self.assertEqual(guard["metadata"]["namespace"], "sample")
        self.assertEqual(guard["spec"]["action"], "DENY")

        # Mutually exclusive with legacy proxy.enabled
        values["proxy"] = {
            "enabled": True,
            "upstream": "http://sample-ui:8080",
            "issuerURL": (
                "https://openbao.example.invalid/v1/identity/oidc/provider/sample-ui"
            ),
            "redirectURL": "https://sample.example.invalid/oauth2/callback",
        }
        bad = subprocess.run(
            ["helm", "template", "sample-web-access", str(WEB_ACCESS), "-f", "-"],
            input=yaml.safe_dump(values),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("mutually exclusive", bad.stderr)


if __name__ == "__main__":
    unittest.main()
