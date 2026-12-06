"""Stream Kubernetes Events as one-line JSON to stdout for VictoriaLogs collection."""

from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import signal
import ssl
import sys
import time
from typing import Any
from urllib.parse import urlencode

Document = dict[str, Any]
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
WATCH_TIMEOUT_SECONDS = 300
BACKOFF_SECONDS = 5


def format_event(event: Document) -> Document:
    """Extract compact, queryable fields from a core/v1 Event object."""
    meta = event.get("metadata") or {}
    involved = event.get("involvedObject") or {}
    series = event.get("series") or {}
    return {
        "source": "k8s-event-watcher",
        "type": event.get("type"),
        "reason": event.get("reason"),
        "message": event.get("message"),
        "namespace": involved.get("namespace") or meta.get("namespace"),
        "involved_kind": involved.get("kind"),
        "involved_name": involved.get("name"),
        "involved_uid": involved.get("uid"),
        "count": event.get("count") or series.get("count"),
        "first_timestamp": event.get("firstTimestamp") or event.get("eventTime"),
        "last_timestamp": (
            event.get("lastTimestamp")
            or series.get("lastObservedTime")
            or event.get("eventTime")
        ),
    }


def _api_config() -> tuple[str, int, ssl.SSLContext, dict[str, str]]:
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = int(os.environ["KUBERNETES_SERVICE_PORT"])
    context = ssl.create_default_context(cafile=str(SERVICE_ACCOUNT / "ca.crt"))
    token = (SERVICE_ACCOUNT / "token").read_text().strip()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    return host, port, context, headers


def current_resource_version(
    host: str, port: int, context: ssl.SSLContext, headers: dict[str, str]
) -> str:
    """Read current Event list resourceVersion to avoid replaying old Events on boot."""
    conn = HTTPSConnection(host, port, context=context, timeout=15)
    try:
        conn.request("GET", "/api/v1/events?limit=1", headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"Event list failed (HTTP {response.status})")
            payload: Document = json.load(response)
            rv = str(payload.get("metadata", {}).get("resourceVersion", ""))
            if not rv:
                raise RuntimeError("Event list response missing resourceVersion")
            return rv
    finally:
        conn.close()


def process_watch_line(raw: bytes, resource_version: str) -> tuple[str, bool]:
    """Handle one watch stream line; returns (new_resource_version, reset_needed)."""
    if not raw.strip():
        return resource_version, False
    envelope: Document = json.loads(raw)
    ev_type = envelope.get("type")
    obj = envelope.get("object")
    if not isinstance(obj, dict):
        return resource_version, False
    if ev_type == "ERROR":
        code = obj.get("code")
        if code == 410:
            return "", True
        raise RuntimeError(f"Kubernetes watch error: {obj.get('message', code)}")
    new_rv = str(obj.get("metadata", {}).get("resourceVersion") or resource_version)
    if ev_type in ("ADDED", "MODIFIED"):
        print(json.dumps(format_event(obj), separators=(",", ":")), flush=True)
    return new_rv, False


def watch_once(
    host: str,
    port: int,
    context: ssl.SSLContext,
    headers: dict[str, str],
    resource_version: str,
) -> tuple[str, bool]:
    """Stream events until server timeout or 410 Gone."""
    query = urlencode(
        {
            "watch": "1",
            "allowWatchBookmarks": "true",
            "timeoutSeconds": str(WATCH_TIMEOUT_SECONDS),
            "resourceVersion": resource_version,
        }
    )
    conn = HTTPSConnection(
        host, port, context=context, timeout=2 * WATCH_TIMEOUT_SECONDS + 30
    )
    try:
        conn.request("GET", f"/api/v1/events?{query}", headers=headers)
        with conn.getresponse() as response:
            if response.status == 410:
                return "", True
            if response.status != 200:
                raise RuntimeError(f"Event watch failed (HTTP {response.status})")
            while True:
                line = response.readline()
                if not line:
                    return resource_version, False
                resource_version, reset = process_watch_line(line, resource_version)
                if reset:
                    return "", True
    finally:
        conn.close()


def main() -> None:
    def _stop(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    resource_version = ""
    while True:
        try:
            host, port, context, headers = _api_config()
            if not resource_version:
                resource_version = current_resource_version(
                    host, port, context, headers
                )
            resource_version, reset = watch_once(
                host, port, context, headers, resource_version
            )
            if reset:
                resource_version = ""
        except SystemExit:
            raise
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "source": "k8s-event-watcher",
                        "level": "warning",
                        "error": str(exc),
                    },
                    separators=(",", ":"),
                ),
                file=sys.stderr,
                flush=True,
            )
            time.sleep(BACKOFF_SECONDS)


if __name__ == "__main__":
    main()
