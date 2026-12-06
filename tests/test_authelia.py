"""Offline contracts for Authelia HA, Istio ext_authz, and gateway hardening."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
from typing import Any
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
AUTHELIA_DIR = ROOT / "09-authelia"
WEB_ACCESS = ROOT / "charts/web-access"
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


def load_docs(path: Path) -> list[dict[str, Any]]:
    return [
        doc for doc in yaml.safe_load_all(path.read_text()) if isinstance(doc, dict)
    ]


class AutheliaAndExtAuthzContractsTest(unittest.TestCase):
    def test_authelia_application_and_ha_deployment_contracts(self) -> None:
        kustomization = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
        self.assertIn("09-authelia/app.yml", kustomization["resources"])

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
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        env_names = {e["name"] for e in container["env"]}
        self.assertIn("AUTHELIA_STORAGE_POSTGRES_PASSWORD_FILE", env_names)
        self.assertIn("AUTHELIA_SESSION_REDIS_PASSWORD_FILE", env_names)
        self.assertIn("exec", container["readinessProbe"])
        self.assertIn("exec", container["livenessProbe"])

    def test_istio_extension_provider_and_gateway_hardening_filter(self) -> None:
        istio_app = yaml.safe_load((ROOT / "00-foundation/istio/app.yml").read_text())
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
        self.assertNotIn("x-forwarded-host", http_cfg["includeRequestHeadersInCheck"])
        self.assertEqual(
            http_cfg["includeAdditionalHeadersInCheck"],
            {
                "X-Forwarded-Proto": "%REQ(:SCHEME)%",
                "X-Forwarded-Host": "%REQ(:AUTHORITY)%",
                "X-Forwarded-Uri": "%REQ(:PATH)%",
            },
        )
        self.assertIn("remote-user", http_cfg["headersToUpstreamOnAllow"])
        self.assertIn("location", http_cfg["headersToDownstreamOnDeny"])

        (envoy_filter,) = load_docs(
            ROOT / "00-foundation/istio-gateway/resources/ext-authz-hardening.yaml"
        )
        self.assertEqual(envoy_filter["kind"], "EnvoyFilter")
        self.assertEqual(envoy_filter["metadata"]["namespace"], "istio-gateway")
        patches = envoy_filter["spec"]["configPatches"]
        self.assertEqual(len(patches), 2)
        pre_lua = patches[0]["patch"]["value"]["typed_config"]["default_source_code"][
            "inline_string"
        ]
        self.assertIn("remote-user", pre_lua)
        lua = patches[1]["patch"]["value"]["typed_config"]["default_source_code"][
            "inline_string"
        ]
        self.assertIn("authelia_session=", lua)
        self.assertIn("o_host ~= authority", lua)
        self.assertIn("function envoy_on_response", lua)
        self.assertIn('headers:remove("set-cookie")', lua)
        self.assertIn("norm ~= host_only", lua)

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

        custom = by_key["AuthorizationPolicy", "sample-sample-ui-ext-authz"]
        self.assertEqual(custom["metadata"]["namespace"], "istio-gateway")
        self.assertEqual(custom["spec"]["action"], "CUSTOM")
        self.assertEqual(custom["spec"]["provider"]["name"], "authelia")
        self.assertEqual(
            custom["spec"]["rules"][0]["to"][0]["operation"]["hosts"],
            ["sample.example.invalid", "sample.example.invalid:*"],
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

    def test_authelia_provisioner_executes_against_helper(self) -> None:
        import os
        import tempfile

        docs = load_docs(AUTHELIA_DIR / "resources/provision-credentials.yaml")
        (cm,) = [d for d in docs if d["kind"] == "ConfigMap"]
        script = cm["data"]["provision.py"]
        helper_src = (
            ROOT / "charts/openbao-secrets-helper/files/openbao_secrets_helper.py"
        ).read_text()
        ns: dict[str, Any] = {}
        exec(compile(helper_src, "openbao_secrets_helper.py", "exec"), ns)
        written: dict[str, dict[str, str]] = {}

        def fake_ensure(
            _token: str, path: str, factory: Any, validator: Any
        ) -> dict[str, str]:
            data: dict[str, str] = factory()
            validator(data)
            written[path] = data
            return data

        mod_ns: dict[str, Any] = {
            "__name__": "test_provision",
            "ensure": fake_ensure,
            "fields": ns["fields"],
            "login": lambda _role: "fake-token",
            "random_value": ns["random_value"],
            "run": lambda fn: fn(),
        }
        # Strip helper import lines so we exercise the exact provisioner body.
        body = "\n".join(
            line
            for line in script.splitlines()
            if "openbao_secrets_helper" not in line and "sys.path.insert" not in line
        )
        with tempfile.TemporaryDirectory() as tmp:
            pem = Path(tmp) / "private.pem"
            pem.write_text("-----BEGIN RSA PRIVATE KEY-----\ntest\n")
            prev = os.environ.get("RSA_KEY_PATH")
            os.environ["RSA_KEY_PATH"] = str(pem)
            try:
                exec(compile(body, "provision.py", "exec"), mod_ns)
                mod_ns["main"]()
            finally:
                if prev is None:
                    os.environ.pop("RSA_KEY_PATH", None)
                else:
                    os.environ["RSA_KEY_PATH"] = prev

        self.assertEqual(
            set(written["authelia/core"]),
            {"jwt_secret", "session_secret", "storage_encryption_key"},
        )
        for cid in ("audiobookshelf", "radar", "argocd", "openbao"):
            client_path = f"authelia/oidc-clients/{cid}"
            self.assertEqual(written[client_path]["client_id"], cid)
            self.assertTrue(written[client_path]["client_secret"])
            self.assertRegex(
                written["authelia/oidc"][f"{cid}_secret_hash"],
                r"^\$pbkdf2-sha512\$310000\$[A-Za-z0-9./]+\$[A-Za-z0-9./]+$",
            )
        self.assertEqual(len(written["authelia/oidc"]["hmac_secret"]), 64)
        self.assertIn("BEGIN RSA PRIVATE KEY", written["authelia/oidc"]["jwks_key"])

    def test_infra_uis_use_authelia_ext_authz_and_gateway_ingress(self) -> None:
        gateway_principal = "cluster.local/ns/istio-gateway/sa/istio-gateway-istio"
        ui_specs = (
            (
                "06-platform/longhorn-config/app.yml",
                "longhorn-frontend",
                80,
                False,
                None,
            ),
            (
                "10-victoria-metrics/app.yml",
                "vmsingle-victoria-metrics",
                8428,
                False,
                "10-victoria-metrics/resources/authorization.yaml",
            ),
            (
                "11-victoria-logs/app.yml",
                "victoria-logs-server",
                9428,
                False,
                "11-victoria-logs/resources/authorization.yaml",
            ),
            (
                "13-grafana/app.yml",
                "grafana",
                80,
                False,
                "13-grafana/resources/authorization.yaml",
            ),
        )
        for app_rel, backend_name, backend_port, expect_guard, authz_rel in ui_specs:
            app = yaml.safe_load((ROOT / app_rel).read_text())
            web = next(
                s
                for s in app["spec"]["sources"]
                if s.get("path") == "charts/web-access"
            )
            vals = web["helm"]["valuesObject"]
            self.assertIs(vals["extAuthz"]["enabled"], True, app_rel)
            self.assertNotIn("oidc", vals, app_rel)
            self.assertNotIn("proxy", vals, app_rel)
            self.assertEqual(vals["route"]["backend"]["name"], backend_name, app_rel)
            self.assertEqual(vals["route"]["backend"]["port"], backend_port, app_rel)
            guard_enabled = bool(
                vals["extAuthz"].get("ingressGuard", {}).get("enabled", False)
            )
            self.assertIs(guard_enabled, expect_guard, app_rel)
            if authz_rel is not None:
                authz_docs = load_docs(ROOT / authz_rel)
                principals = [
                    p
                    for d in authz_docs
                    for r in d["spec"]["rules"]
                    for f in r.get("from", [])
                    for p in f["source"].get("notPrincipals", [])
                ]
                self.assertIn(gateway_principal, principals, authz_rel)
                self.assertFalse(
                    any("oidc-proxy" in p for p in principals),
                    authz_rel,
                )

        grafana_app = yaml.safe_load((ROOT / "13-grafana/app.yml").read_text())
        grafana_vals = grafana_app["spec"]["sources"][0]["helm"]["valuesObject"]
        self.assertEqual(
            grafana_vals["grafana.ini"]["auth.proxy"]["header_name"],
            "Remote-User",
        )


if __name__ == "__main__":
    unittest.main()
