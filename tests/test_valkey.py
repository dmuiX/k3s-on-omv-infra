"""Offline security and wiring contracts for the central Valkey infra app."""

from __future__ import annotations

from pathlib import Path
import re
import unittest
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
VALKEY_DIR = ROOT / "08-valkey"
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


def load_docs(path: Path) -> list[dict[str, Any]]:
    return [
        doc for doc in yaml.safe_load_all(path.read_text()) if isinstance(doc, dict)
    ]


class ValkeyContractsTest(unittest.TestCase):
    def test_application_registered_with_restricted_ambient_namespace(self) -> None:
        kustomization = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
        self.assertIn("08-valkey/app.yml", kustomization["resources"])

        app = yaml.safe_load((VALKEY_DIR / "app.yml").read_text())
        self.assertEqual(app["metadata"]["name"], "valkey")
        self.assertEqual(app["spec"]["destination"]["namespace"], "valkey")
        labels = app["spec"]["syncPolicy"]["managedNamespaceMetadata"]["labels"]
        self.assertEqual(labels["istio.io/dataplane-mode"], "ambient")
        self.assertEqual(labels["pod-security.kubernetes.io/enforce"], "restricted")
        source_paths = [s.get("path") for s in app["spec"]["sources"]]
        self.assertIn("08-valkey/resources", source_paths)
        self.assertIn("charts/openbao-secrets-helper", source_paths)

    def test_deployment_is_pinned_restricted_and_cache_only(self) -> None:
        docs = load_docs(VALKEY_DIR / "resources/valkey.yaml")
        (deploy,) = [d for d in docs if d["kind"] == "Deployment"]
        (cm,) = [d for d in docs if d["kind"] == "ConfigMap"]

        conf = cm["data"]["valkey.conf"]
        self.assertIn('save ""', conf)
        self.assertIn("appendonly no", conf)
        self.assertIn("aclfile /run/secrets/valkey/users.acl", conf)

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
        self.assertIn("exec", container["readinessProbe"])
        self.assertIn("exec", container["livenessProbe"])

    def test_acl_disables_default_user_and_scopes_health_probe(self) -> None:
        docs = load_docs(VALKEY_DIR / "resources/credentials.yaml")
        (vss,) = [d for d in docs if d["kind"] == "VaultStaticSecret"]
        transform = vss["spec"]["destination"]["transformation"]
        self.assertIs(transform["excludeRaw"], True)
        acl_template = transform["templates"]["users.acl"]["text"]
        self.assertIn("user default off", acl_template)
        self.assertIn("user health on nopass +ping", acl_template)
        self.assertIn("authelia_password", acl_template)
        self.assertIn("}} ~*", acl_template)
        self.assertIn("-@dangerous", acl_template)

    def test_network_and_ambient_authorization_restrict_port_6379(self) -> None:
        netpols = load_docs(VALKEY_DIR / "resources/network-policy.yaml")
        names = {d["metadata"]["name"] for d in netpols}
        self.assertEqual(names, {"default-deny", "allow-valkey-ingress"})

        authzs = load_docs(VALKEY_DIR / "resources/authorization.yaml")
        (policy,) = authzs
        self.assertEqual(policy["spec"]["action"], "DENY")
        (rule,) = policy["spec"]["rules"]
        self.assertEqual(rule["to"], [{"operation": {"ports": ["6379"]}}])
        self.assertEqual(
            rule["from"][0]["source"]["notPrincipals"],
            ["cluster.local/ns/authelia/sa/authelia"],
        )


if __name__ == "__main__":
    unittest.main()
