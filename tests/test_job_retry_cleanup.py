"""Check which failed Pods the cluster-wide cleanup would actually delete."""

from datetime import UTC, datetime
import io
from pathlib import Path
import runpy
from typing import Any
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = runpy.run_path(
    str(ROOT / "06-platform/job-retry-cleanup/resources/cleanup.py")
)
CLEANUP = MODULE["cleanup"]


class JobRetryCleanupTest(unittest.TestCase):
    def test_delete_mode_needs_the_exact_option(self) -> None:
        with (
            patch("sys.argv", ["cleanup.py", "--d"]),
            patch("sys.stderr", io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            MODULE["main"]()

    def test_only_the_failed_attempt_of_a_successful_job_can_be_deleted(self) -> None:
        jobs: dict[str, dict[str, Any]] = {}
        pods: list[dict[str, Any]] = []
        for name, condition in (
            ("recovered", "Complete"),
            ("terminal-failure", "Failed"),
            ("still-retrying", None),
            ("replaced", "Complete"),
            ("with-retention", "Complete"),
            ("earlier-diagnostics", "Complete"),
            ("work-queue", "Complete"),
            ("ephemeral-volume", "Complete"),
        ):
            jobs[name] = {
                "metadata": {"uid": name if name != "replaced" else "new-job-uid"},
                # The API server defaults completions to 1; only a work-queue
                # Job keeps it unset, and its failed worker is not a retry.
                "spec": {
                    **({} if name == "work-queue" else {"completions": 1}),
                    **(
                        {"ttlSecondsAfterFinished": 86400}
                        if name == "with-retention"
                        else {}
                    ),
                },
                "status": {
                    "conditions": (
                        [{"type": condition, "status": "True"}] if condition else []
                    ),
                    "completionTime": "2026-12-04T20:30:00Z",
                },
            }
            pods.append(
                {
                    "metadata": {
                        "namespace": "kube-system",
                        "name": name + "-attempt",
                        "uid": name + "-pod-uid",
                        "resourceVersion": "37",
                        "ownerReferences": [
                            {
                                "controller": True,
                                "apiVersion": "batch/v1",
                                "kind": "Job",
                                "uid": name,
                                "name": name,
                            }
                        ],
                    },
                    "status": {"phase": "Failed"},
                }
            )
        by_name = {pod["metadata"]["name"]: pod for pod in pods}
        # Evidence from an earlier container run must protect the Pod as well.
        by_name["earlier-diagnostics-attempt"]["status"]["containerStatuses"] = [
            {"lastState": {"terminated": {"message": "earlier failure"}}}
        ]
        # Deleting the Pod would also delete its own ephemeral volume claim.
        by_name["ephemeral-volume-attempt"]["spec"] = {
            "volumes": [{"name": "scratch", "ephemeral": {}}]
        }
        deletes: list[tuple[str, dict[str, Any] | None]] = []

        def request(
            method: str, path: str, body: dict[str, Any] | None
        ) -> dict[str, Any]:
            if method == "DELETE":
                deletes.append((path, body))
                return {}
            if path.startswith("/api/v1/pods?"):
                return {"metadata": {}, "items": pods}
            return jobs[path.rsplit("/", 1)[-1]]

        cutoff = datetime(2026, 12, 4, 20, 45, tzinfo=UTC)
        with patch("builtins.print"):
            CLEANUP(request, cutoff, delete=False)
            self.assertEqual(deletes, [])
            CLEANUP(request, cutoff, delete=True)
        self.assertEqual(
            deletes,
            [
                (
                    "/api/v1/namespaces/kube-system/pods/recovered-attempt",
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {
                            "uid": "recovered-pod-uid",
                            "resourceVersion": "37",
                        },
                    },
                )
            ],
        )
