"""Exercise the cleanup decision and the API writes against synthetic responses."""

import copy
from datetime import UTC, datetime
from pathlib import Path
import runpy
from typing import Any
import unittest
from unittest.mock import patch

from workload_contracts import render_kustomization

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "06-platform/job-retry-cleanup/resources"
CLEANUP = runpy.run_path(str(BUNDLE / "cleanup.py"))["cleanup"]
CUTOFF = datetime(2026, 12, 4, 20, 45, tzinfo=UTC)
PODS = "/api/v1/pods?fieldSelector=status.phase%3DFailed&limit=100"
FAILED_POD = "/api/v1/namespaces/kube-system/pods/test-retry"
PARENT = "/apis/batch/v1/namespaces/kube-system/jobs/test"


class JobRetryCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pod: dict[str, Any] = {
            "metadata": {
                "namespace": "kube-system",
                "name": "test-retry",
                "uid": "pod-uid",
                "resourceVersion": "37",
                "ownerReferences": [
                    {
                        "controller": True,
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "uid": "job-uid",
                        "name": "test",
                    }
                ],
            },
            "status": {"phase": "Failed"},
        }
        self.job: dict[str, Any] | None = {
            "metadata": {"uid": "job-uid"},
            "status": {
                "conditions": [{"type": "Complete", "status": "True"}],
                "completionTime": "2026-12-04T20:44:59Z",
            },
        }
        self.delete_response: dict[str, Any] | None = {"kind": "Status"}
        self.deletes: list[tuple[str, dict[str, Any] | None]] = []

    def run_cleanup(self, *, delete: bool) -> None:
        def request(
            method: str, path: str, body: dict[str, Any] | None
        ) -> dict[str, Any] | None:
            if method == "DELETE":
                self.deletes.append((path, body))
                return self.delete_response
            self.assertEqual(method, "GET")
            self.assertIsNone(body)
            if path == PODS:
                return {"metadata": {"continue": "a+b"}, "items": []}
            if path == PODS + "&continue=a%2Bb":
                return {"metadata": {}, "items": [self.pod]}
            self.assertEqual(path, PARENT)
            return self.job

        with patch("builtins.print"):
            CLEANUP(request, CUTOFF, delete=delete)

    def test_removes_only_the_uid_and_version_it_evaluated(self) -> None:
        self.run_cleanup(delete=True)
        self.assertEqual(
            self.deletes,
            [
                (
                    FAILED_POD,
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {"uid": "pod-uid", "resourceVersion": "37"},
                    },
                )
            ],
        )

    def test_preview_never_writes(self) -> None:
        self.run_cleanup(delete=False)
        self.assertEqual(self.deletes, [])

    def test_conflict_does_not_retry_the_delete(self) -> None:
        self.delete_response = None
        self.run_cleanup(delete=True)
        self.assertEqual(len(self.deletes), 1)

    def test_incomplete_terminal_failed_recent_or_replaced_jobs_are_not_touched(
        self,
    ) -> None:
        initial = self.job
        assert initial is not None
        for key, value in (
            ("conditions", []),
            ("conditions", [{"type": "Failed", "status": "True"}]),
            ("conditions", [{"type": "Complete", "status": "False"}]),
            ("completionTime", "2026-12-04T20:45:01Z"),
        ):
            with self.subTest(key=key, value=value):
                job = copy.deepcopy(initial)
                job["status"][key] = value
                self.job = job
                self.run_cleanup(delete=True)
                self.assertEqual(self.deletes, [])
        for meta in (
            {"uid": "different"},
            {"uid": "job-uid", "deletionTimestamp": "now"},
        ):
            self.job = {**initial, "metadata": meta}
            self.run_cleanup(delete=True)
            self.assertEqual(self.deletes, [])
        self.job = None
        self.run_cleanup(delete=True)
        self.assertEqual(self.deletes, [])

    def test_existing_ttl_indexed_jobs_and_termination_messages_are_preserved(
        self,
    ) -> None:
        initial = self.job
        assert initial is not None
        specs: tuple[dict[str, Any], ...] = (
            {"ttlSecondsAfterFinished": 86400},
            {"completionMode": "Indexed"},
        )
        for spec in specs:
            self.job = {**initial, "spec": spec}
            self.run_cleanup(delete=True)
        self.job = initial
        self.pod["status"]["initContainerStatuses"] = [
            {"state": {"terminated": {"message": "diagnostic evidence"}}}
        ]
        self.run_cleanup(delete=True)
        self.assertEqual(self.deletes, [])

    def test_running_successful_unowned_unrelated_and_deleting_pods_stay(self) -> None:
        initial = self.pod
        for phase in ("Running", "Succeeded"):
            self.pod = {**initial, "status": {"phase": phase}}
            self.run_cleanup(delete=True)
        metadata_changes: tuple[dict[str, Any], ...] = (
            {"ownerReferences": []},
            {
                "ownerReferences": [
                    {"apiVersion": "apps/v1", "kind": "ReplicaSet", "controller": True}
                ]
            },
            {"deletionTimestamp": "now"},
        )
        for more in metadata_changes:
            self.pod = {**initial, "metadata": {**initial["metadata"], **more}}
            self.run_cleanup(delete=True)
        self.assertEqual(self.deletes, [])

    def test_rendered_initial_rollout_is_suspended_and_cannot_delete(self) -> None:
        docs = render_kustomization(ROOT, BUNDLE)
        (cron,) = [doc for doc in docs if doc["kind"] == "CronJob"]
        (role,) = [doc for doc in docs if doc["kind"] == "ClusterRole"]
        (policy,) = [doc for doc in docs if doc["kind"] == "NetworkPolicy"]
        self.assertIs(cron["spec"]["suspend"], True)
        self.assertEqual(cron["spec"]["timeZone"], "Europe/Berlin")
        self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
        pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "job-retry-cleanup")
        self.assertNotIn("--delete", pod["containers"][0]["command"])
        self.assertEqual(
            role["rules"],
            [
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
                {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["get"]},
            ],
        )
        self.assertEqual(policy["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("egress", policy["spec"])


if __name__ == "__main__":
    unittest.main()
