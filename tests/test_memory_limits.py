"""Native RAM-cap strategic merge and disposable Kubernetes API admission tests."""

import copy
import json
import unittest

import test_timezone_defaults as timezone
from workload_contracts import Document, Repository

# Unique (application, chart, native resources path) entries checked by k3s admission.
CAPPED_PROFILES = (
    ("argocd-config", "argo-cd", "applicationSet.resources"),
    ("argocd-config", "argo-cd", "dex.resources"),
    ("argocd-config", "argo-cd", "notifications.resources"),
    ("argocd-config", "argo-cd", "redis.resources"),
    ("cert-manager", "cert-manager", "cainjector.resources"),
    ("cert-manager", "cert-manager", "webhook.resources"),
    ("kube-prometheus-stack", "kube-prometheus-stack", "prometheusOperator.resources"),
    ("kube-prometheus-stack", "kube-prometheus-stack", "kube-state-metrics.resources"),
    ("kube-prometheus-stack", "kube-prometheus-stack", "grafana.sidecar.resources"),
    ("istio-core", "ztunnel", "resources"),
    ("crossplane", "crossplane", "resourcesRBACManager"),
)
RELOADER = "prometheusOperator.prometheusConfigReloader.resources"


def resources(repo: Repository, app: str, chart: str, path: str) -> Document:
    """Find the exact chart source's resource block by dot-delimited values path."""
    source = next(
        s for s in repo.apps[app]["spec"]["sources"] if s.get("chart") == chart
    )
    result: Document = source["helm"]["valuesObject"]
    for part in path.split("."):
        result = result[part]
    return result


def init_override(repo: Repository) -> Document:
    """Require the existing unique named resource-only Prometheus init patch."""
    values: Document = repo.apps["kube-prometheus-stack"]["spec"]["sources"][0]["helm"][
        "valuesObject"
    ]
    result: Document
    (result,) = values["prometheus"]["prometheusSpec"]["initContainers"]
    return result


@unittest.skipUnless(timezone.TEST_CONTAINER, "Owned isolated native API required")
class NativeMemoryLimitApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Exact owned-container/no-bind/no-network guard; never host kubeconfig.
        timezone.NativeTimezoneAdmissionTest.setUpClass()

    def merged_reloader(self, omit_init_cap: bool = False) -> tuple[Document, Document]:
        """Use kubectl's real strategic merge, not a Python operator simulation."""
        repo = Repository()
        default = resources(
            repo, "kube-prometheus-stack", "kube-prometheus-stack", RELOADER
        )
        original = {
            "name": "init-config-reloader",
            "image": "registry.k8s.io/pause:3.10",
            "args": ["synthetic-generated-args-unchanged"],
            "resources": copy.deepcopy(default),
        }
        resource = timezone.pod(
            [
                {
                    "name": "config-reloader",
                    "image": "registry.k8s.io/pause:3.10",
                    "resources": copy.deepcopy(default),
                }
            ]
        )
        resource["metadata"] = {"name": "memory-limit-reloader-probe"}
        resource["spec"]["initContainers"] = [copy.deepcopy(original)]
        override = copy.deepcopy(init_override(repo))
        if omit_init_cap:
            override["resources"].pop("limits", None)
        merged: Document = json.loads(
            timezone.NativeTimezoneAdmissionTest.kubectl(
                "patch",
                "--local=true",
                "--type=strategic",
                "-f",
                "-",
                "-p",
                json.dumps({"spec": {"initContainers": [override]}}),
                "-o",
                "json",
                resource=resource,
            )
        )
        return merged, original

    def test_native_named_merge_and_admission_preserve_init_and_requests(self) -> None:
        repo = Repository()
        merged, original = self.merged_reloader()
        init = merged["spec"]["initContainers"][0]
        self.assertEqual(init["args"], original["args"])
        self.assertEqual(init["image"], original["image"])
        self.assertEqual(init["resources"], init_override(repo)["resources"])
        admitted = timezone.NativeTimezoneAdmissionTest.admit(merged)
        self.assertEqual(
            admitted["spec"]["initContainers"][0]["resources"], init["resources"]
        )
        self.assertEqual(
            admitted["spec"]["containers"][0]["resources"],
            merged["spec"]["containers"][0]["resources"],
        )

    def test_inherited_small_default_without_init_limit_is_rejected(self) -> None:
        repo = Repository()
        default_limit = resources(
            repo, "kube-prometheus-stack", "kube-prometheus-stack", RELOADER
        )["limits"]["memory"]
        merged, _ = self.merged_reloader(omit_init_cap=True)
        self.assertEqual(
            merged["spec"]["initContainers"][0]["resources"]["limits"]["memory"],
            default_limit,
        )
        with self.assertRaisesRegex(
            AssertionError, "must be less than or equal to memory limit"
        ):
            timezone.NativeTimezoneAdmissionTest.admit(merged)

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
                for section, values_map in copy.deepcopy(native).items()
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
