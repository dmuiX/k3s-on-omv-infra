"""Remove only terminal failed Pods of successfully completed Kubernetes Jobs."""

import argparse
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import ssl
from typing import Any
from urllib.parse import quote, urlencode

Document = dict[str, Any]
Request = Callable[[str, str, Document | None], Document | None]
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
GRACE = timedelta(minutes=15)


def failed_pods(request: Request) -> Iterator[Document]:
    query = {"fieldSelector": "status.phase=Failed", "limit": "100"}
    while True:
        page = request("GET", "/api/v1/pods?" + urlencode(query), None)
        if page is None:
            raise RuntimeError("Failed Pod listing is unavailable")
        yield from page["items"]
        cursor = page["metadata"].get("continue")
        if not cursor:
            return
        query["continue"] = cursor


def eligible(job: Document, owner: Document, cutoff: datetime) -> bool:
    if job["metadata"]["uid"] != owner["uid"] or job["metadata"].get(
        "deletionTimestamp"
    ):
        return False
    spec = job.get("spec", {})
    # Respect existing retention. An Indexed Job can succeed with failed indices
    # that were not retried, so its overall success is not enough either. A Job
    # without completions is a work queue: a failed worker was not retried.
    if (
        spec.get("ttlSecondsAfterFinished") is not None
        or spec.get("completionMode") == "Indexed"
        or spec.get("completions") is None
    ):
        return False
    status = job.get("status", {})
    conditions = {
        c["type"] for c in status.get("conditions", []) if c["status"] == "True"
    }
    if "Complete" not in conditions or "Failed" in conditions:
        return False
    completed = status.get("completionTime")
    return bool(completed and datetime.fromisoformat(completed) <= cutoff)


def _container_summary(statuses: list[Document]) -> list[Document]:
    items: list[Document] = []
    for entry in statuses:
        record: Document = {
            "name": entry.get("name"),
            "restartCount": entry.get("restartCount", 0),
        }
        for field in ("state", "lastState"):
            terminated = entry.get(field, {}).get("terminated")
            if isinstance(terminated, dict):
                record[field] = {
                    "exitCode": terminated.get("exitCode"),
                    "signal": terminated.get("signal"),
                    "reason": terminated.get("reason"),
                    "message": terminated.get("message"),
                }
        items.append(record)
    return items


def _format_container_outcomes(
    init_statuses: list[Document], container_statuses: list[Document]
) -> str:
    parts: list[str] = []
    for entry in init_statuses + container_statuses:
        state = entry.get("state") or entry.get("lastState") or {}
        if not isinstance(state, dict) or not state:
            continue
        reason = state.get("reason") or "Terminated"
        exit_code = state.get("exitCode")
        detail = f"{reason} exit={exit_code}" if exit_code is not None else str(reason)
        parts.append(f"{entry.get('name')}={detail}")
    return ", ".join(parts)


def pod_status_record(pod: Document, job_name: str, action: str) -> Document:
    """Build a compact one-line JSON summary of a Failed Pod before deletion."""
    meta, spec, status = pod["metadata"], pod.get("spec", {}), pod["status"]
    init_summary = _container_summary(status.get("initContainerStatuses", []))
    container_summary = _container_summary(status.get("containerStatuses", []))
    outcomes = _format_container_outcomes(init_summary, container_summary)
    node = spec.get("nodeName") or "-"
    details = f"job={job_name}, node={node}"
    if outcomes:
        details = f"{details}, {outcomes}"
    summary = f"Failed Pod {meta['namespace']}/{meta['name']} ({details})"
    pod_message = status.get("message")
    message = f"{summary}: {pod_message}" if pod_message else summary
    return {
        "source": "job-retry-cleanup",
        "action": action,
        "namespace": meta["namespace"],
        "pod": meta["name"],
        "uid": meta.get("uid"),
        "job": job_name,
        "node": spec.get("nodeName"),
        "phase": status.get("phase"),
        "reason": status.get("reason"),
        "message": message,
        "conditions": [
            {
                "type": c.get("type"),
                "status": c.get("status"),
                "reason": c.get("reason"),
                "message": c.get("message"),
            }
            for c in status.get("conditions", [])
        ],
        "initContainers": init_summary,
        "containers": container_summary,
    }


def cleanup(request: Request, cutoff: datetime, *, delete: bool) -> None:
    candidates = removed = 0
    for pod in failed_pods(request):
        meta, status = pod["metadata"], pod["status"]
        if status.get("phase") != "Failed" or meta.get("deletionTimestamp"):
            continue
        # Deleting the Pod also deletes the claim of its ephemeral volumes.
        if any("ephemeral" in v for v in pod.get("spec", {}).get("volumes", [])):
            continue
        # Termination messages in Pod status are not necessarily in shipped logs.
        if any(
            c.get(field, {}).get("terminated", {}).get("message")
            for field in ("state", "lastState")
            for key in (
                "containerStatuses",
                "initContainerStatuses",
                "ephemeralContainerStatuses",
            )
            for c in status.get(key, [])
        ):
            continue
        owners = [
            ref for ref in meta.get("ownerReferences", []) if ref.get("controller")
        ]
        if len(owners) != 1:
            continue
        owner = owners[0]
        if (owner["apiVersion"], owner["kind"]) != ("batch/v1", "Job"):
            continue
        namespace = quote(meta["namespace"], safe="")
        job_name = quote(owner["name"], safe="")
        job = request(
            "GET", f"/apis/batch/v1/namespaces/{namespace}/jobs/{job_name}", None
        )
        if job is None or not eligible(job, owner, cutoff):
            continue
        candidates += 1
        name = quote(meta["name"], safe="")
        record = pod_status_record(
            pod, owner["name"], "delete" if delete else "preview"
        )
        print(json.dumps(record, separators=(",", ":")), flush=True)
        if not delete:
            print(f"Candidate: {namespace}/{name} (Job: {job_name})", flush=True)
            continue
        result = request(
            "DELETE",
            f"/api/v1/namespaces/{namespace}/pods/{name}",
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {
                    "uid": meta["uid"],
                    "resourceVersion": meta["resourceVersion"],
                },
            },
        )
        if result is not None:
            removed += 1
            print(f"Deleted: {namespace}/{name} (Job: {job_name})", flush=True)
    print(f"Candidates: {candidates}; deleted: {removed}", flush=True)


def kube_request() -> Request:
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = int(os.environ["KUBERNETES_SERVICE_PORT"])
    context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    token = (SERVICE_ACCOUNT / "token").read_text().strip()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def send(method: str, path: str, body: Document | None) -> Document | None:
        conn = HTTPSConnection(host, port, context=context, timeout=10)
        try:
            conn.request(
                method, path, json.dumps(body) if body is not None else None, headers
            )
            with conn.getresponse() as response:
                if response.status == 404 or (
                    method == "DELETE" and response.status == 409
                ):
                    return None  # Gone, or the Pod changed since the list snapshot.
                if not 200 <= response.status < 300:
                    raise RuntimeError(
                        f"Kubernetes {method} failed (HTTP {response.status})"
                    )
                payload: Document = json.load(response)
                return payload
        finally:
            conn.close()

    return send


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--delete", action="store_true", help="Delete instead of previewing"
    )
    args = parser.parse_args()
    cleanup(kube_request(), datetime.now(UTC) - GRACE, delete=args.delete)


if __name__ == "__main__":
    main()
