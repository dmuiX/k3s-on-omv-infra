"""Check that Kubernetes admission preserves deployed workload resource profiles."""

import unittest

import test_timezone_defaults as timezone
from workload_contracts import Document, Repository

# (Application, chart, native resources path) entries checked by k3s admission.
CAPPED_PROFILES = (
    ("argocd-config", "argo-cd", "applicationSet.resources"),
    ("argocd-config", "argo-cd", "dex.resources"),
    ("argocd-config", "argo-cd", "notifications.resources"),
    ("argocd-config", "argo-cd", "redis.resources"),
    ("cert-manager", "cert-manager", "cainjector.resources"),
    ("cert-manager", "cert-manager", "webhook.resources"),
    ("victoria-metrics", "victoria-metrics-k8s-stack", "kube-state-metrics.resources"),
    ("istio-core", "ztunnel", "resources"),
    ("crossplane", "crossplane", "resourcesRBACManager"),
)


def resources(repo: Repository, app: str, chart: str, path: str) -> Document:
    """Find the exact chart source's resource block by dot-delimited values path."""
    source = next(
        s for s in repo.apps[app]["spec"]["sources"] if s.get("chart") == chart
    )
    result: Document = source["helm"]["valuesObject"]
    for part in path.split("."):
        result = result[part]
    return result


@unittest.skipUnless(timezone.TEST_CONTAINER, "Owned isolated native API required")
class NativeMemoryLimitApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Exact owned-container/no-bind/no-network guard; never host kubeconfig.
        timezone.NativeTimezoneAdmissionTest.setUpClass()

    def test_api_keeps_explicit_requests_and_existing_cpu_caps(self) -> None:
        repo = Repository()
        containers: list[Document] = []
        for index, (app, chart, path) in enumerate(CAPPED_PROFILES):
            native = resources(repo, app, chart, path)
            self.assertTrue(native.get("requests", {}).get("cpu"))
            self.assertTrue(native.get("requests", {}).get("memory"))
            self.assertTrue(native.get("limits", {}).get("memory"))
            # Helm removes keys set to null during values merge; the raw Kubernetes API
            # would instead interpret a literal null Quantity as 0.
            rendered: Document = {
                section: {k: v for k, v in values_map.items() if v is not None}
                for section, values_map in native.items()
            }
            containers.append(
                {
                    "name": f"profile-{index}",
                    "image": "registry.k8s.io/pause:3.10",
                    "resources": rendered,
                }
            )
        admitted = timezone.NativeTimezoneAdmissionTest.admit(timezone.pod(containers))
        self.assertEqual(
            [c["resources"] for c in admitted["spec"]["containers"]],
            [c["resources"] for c in containers],
        )


if __name__ == "__main__":
    unittest.main()
