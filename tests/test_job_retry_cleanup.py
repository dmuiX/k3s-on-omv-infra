"""Check which failed Pods the cluster-wide cleanup would actually delete."""

from datetime import UTC, datetime
import io
import json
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
WATCHER = runpy.run_path(
    str(ROOT / "06-platform/job-retry-cleanup/resources/event_watcher.py")
)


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
                ),
                (
                    "/api/v1/namespaces/kube-system/pods/with-retention-attempt",
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {
                            "uid": "with-retention-pod-uid",
                            "resourceVersion": "37",
                        },
                    },
                ),
            ],
        )

    def test_pod_status_json_is_emitted_before_delete(self) -> None:
        pod = {
            "metadata": {
                "namespace": "victoria-metrics",
                "name": "vm-backup-1",
                "uid": "pod-uid-1",
                "resourceVersion": "42",
                "ownerReferences": [
                    {
                        "controller": True,
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "uid": "job-uid-1",
                        "name": "vm-backup",
                    }
                ],
            },
            "spec": {"nodeName": "omv"},
            "status": {
                "phase": "Failed",
                "reason": "Error",
                "initContainerStatuses": [
                    {
                        "name": "verify",
                        "restartCount": 0,
                        "state": {
                            "terminated": {
                                "exitCode": 1,
                                "reason": "Error",
                            }
                        },
                    }
                ],
                "containerStatuses": [],
            },
        }
        job = {
            "metadata": {"uid": "job-uid-1"},
            "spec": {"completions": 1},
            "status": {
                "conditions": [{"type": "Complete", "status": "True"}],
                "completionTime": "2026-12-04T20:30:00Z",
            },
        }

        def request(
            method: str, path: str, body: dict[str, Any] | None
        ) -> dict[str, Any]:
            if path.startswith("/api/v1/pods?"):
                return {"metadata": {}, "items": [pod]}
            if method == "GET":
                return job
            return {}

        buf = io.StringIO()
        cutoff = datetime(2026, 12, 4, 20, 45, tzinfo=UTC)
        with patch("sys.stdout", buf):
            CLEANUP(request, cutoff, delete=False)
        first_line = json.loads(buf.getvalue().splitlines()[0])
        self.assertEqual(first_line["source"], "job-retry-cleanup")
        self.assertEqual(first_line["action"], "preview")
        self.assertEqual(first_line["pod"], "vm-backup-1")
        self.assertEqual(first_line["node"], "omv")
        self.assertEqual(first_line["initContainers"][0]["state"]["exitCode"], 1)
        self.assertEqual(
            first_line["message"],
            "Failed Pod victoria-metrics/vm-backup-1 "
            "(job=vm-backup, node=omv, verify=Error exit=1)",
        )

    def test_event_watcher_formats_events_tracks_bookmarks_and_resets_on_410(
        self,
    ) -> None:
        buf = io.StringIO()
        added = json.dumps(
            {
                "type": "ADDED",
                "object": {
                    "metadata": {"namespace": "longhorn", "resourceVersion": "101"},
                    "type": "Warning",
                    "reason": "BackOff",
                    "message": "Back-off restarting failed container",
                    "involvedObject": {
                        "kind": "Pod",
                        "name": "trim-1",
                        "namespace": "longhorn",
                        "uid": "u1",
                    },
                    "count": 2,
                    "firstTimestamp": "2026-12-06T01:00:00Z",
                    "lastTimestamp": "2026-12-06T01:01:00Z",
                },
            }
        ).encode()
        bookmark = json.dumps(
            {"type": "BOOKMARK", "object": {"metadata": {"resourceVersion": "105"}}}
        ).encode()
        deleted = json.dumps(
            {"type": "DELETED", "object": {"metadata": {"resourceVersion": "106"}}}
        ).encode()
        gone = json.dumps({"type": "ERROR", "object": {"code": 410}}).encode()
        other_err = json.dumps(
            {"type": "ERROR", "object": {"code": 500, "message": "internal"}}
        ).encode()

        with patch("sys.stdout", buf):
            rv, reset = WATCHER["process_watch_line"](added, "100")
            self.assertEqual((rv, reset), ("101", False))
            rv, reset = WATCHER["process_watch_line"](bookmark, rv)
            self.assertEqual((rv, reset), ("105", False))
            rv, reset = WATCHER["process_watch_line"](deleted, rv)
            self.assertEqual((rv, reset), ("106", False))
            rv, reset = WATCHER["process_watch_line"](gone, rv)
            self.assertEqual((rv, reset), ("", True))
            with self.assertRaises(RuntimeError):
                WATCHER["process_watch_line"](other_err, "106")

        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        emitted = json.loads(lines[0])
        self.assertEqual(emitted["source"], "k8s-event-watcher")
        self.assertEqual(emitted["reason"], "BackOff")
        self.assertEqual(emitted["involved_name"], "trim-1")

        series_event = WATCHER["format_event"](
            {
                "metadata": {"namespace": "default"},
                "eventTime": "2026-12-06T01:00:00Z",
                "series": {"count": 4, "lastObservedTime": "2026-12-06T01:04:00Z"},
            }
        )
        self.assertEqual(series_event["count"], 4)
        self.assertEqual(series_event["last_timestamp"], "2026-12-06T01:04:00Z")
