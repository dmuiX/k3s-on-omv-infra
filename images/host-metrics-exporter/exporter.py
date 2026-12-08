"""Unified host-metrics-exporter for Bees deduplication and S.M.A.R.T. stats."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# --- Bees deduplication parser ---
UNIT_MULT = {
    "B": 1,
    "K": 1024,
    "M": 1024**2,
    "G": 1024**3,
    "T": 1024**4,
    "P": 1024**5,
}
KNOWN_BUCKETS = {"max", "32M", "8M", "2M", "512K", "128K"}
SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)([BKMGTP])$")
DEDUP_BYTES_RE = re.compile(r"\bdedup_bytes=([0-9.eE+\-]+)")
ACTIVE_WINDOW_SECONDS = 1800
MAX_STATS_BYTES = 65536

# --- S.M.A.R.T. constants ---
VIRTUAL_MODELS = {"iet virtual-disk", "unknown", ""}
SMARTCTL_TIMEOUT_SECONDS = 25
SANDISK_32MIB_BYTES = 32 * 1024 * 1024
NVME_DATA_UNIT_BYTES = 512000
ATA_WEAR_ATTR_IDS = {177, 231, 233}
ATA_ERROR_ATTR_IDS = {5, 197, 198}


def safe_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError:
        return 0.0
    return val if math.isfinite(val) else 0.0


def parse_size_bytes(token: str) -> float:
    match = SIZE_RE.match(token.strip())
    if not match:
        return 0.0
    val = safe_float(match.group(1))
    return val * UNIT_MULT[match.group(2)]


def read_regular_text(path: Path) -> tuple[str, float] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        chunks: list[bytes] = []
        remaining = MAX_STATS_BYTES
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace"), st.st_mtime
    finally:
        os.close(fd)


def parse_beesstats(text: str) -> dict[str, Any]:
    section = ""
    total_dedup_bytes = 0.0
    rate_dedup_bps = 0.0
    total_size_bytes = 0.0
    weighted_done = 0.0
    weighted_total = 0.0
    buckets: dict[str, float] = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("TOTAL:"):
            section = "TOTAL"
            continue
        if line.startswith("RATES:"):
            section = "RATES"
            continue
        if line.startswith("PROGRESS:") or line.startswith("extsz"):
            section = "PROGRESS"
            continue

        if section == "TOTAL":
            m = DEDUP_BYTES_RE.search(line)
            if m:
                total_dedup_bytes = max(0.0, safe_float(m.group(1)))
        elif section == "RATES":
            m = DEDUP_BYTES_RE.search(line)
            if m:
                rate_dedup_bps = max(0.0, safe_float(m.group(1)))
        elif section == "PROGRESS":
            if line.startswith("---"):
                continue
            parts = line.split()
            if len(parts) < 4:
                continue
            if parts[0] == "total":
                total_size_bytes = parse_size_bytes(parts[1])
                continue
            try:
                datasz = parse_size_bytes(parts[1])
                point = int(parts[2])
                gen_min = int(parts[3])
            except ValueError:
                continue
            if datasz <= 0:
                continue
            pct = 100.0 if gen_min > 0 else max(0.0, min(100.0, point / 10000.0))
            weighted_done += datasz * pct
            weighted_total += datasz
            if parts[0] in KNOWN_BUCKETS:
                buckets[parts[0]] = round(pct, 2)

    progress_pct = (
        round(weighted_done / weighted_total, 2) if weighted_total > 0 else 0.0
    )
    if total_size_bytes == 0.0 and weighted_total > 0:
        total_size_bytes = weighted_total

    return {
        "dedup_bytes_total": total_dedup_bytes,
        "dedup_bytes_per_second": rate_dedup_bps,
        "size_bytes": total_size_bytes,
        "progress_percent": progress_pct,
        "buckets": buckets,
    }


def escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def collect_bees_lines(srv_root: Path, now: float) -> list[str]:
    lines = [
        "# HELP bees_volume_active Whether a bees volume updated within 30m.",
        "# TYPE bees_volume_active gauge",
        "# HELP bees_volume_progress_percent Weighted crawl progress percentage.",
        "# TYPE bees_volume_progress_percent gauge",
        "# HELP bees_bucket_progress_percent Per-bucket crawl progress percentage.",
        "# TYPE bees_bucket_progress_percent gauge",
        "# HELP bees_volume_dedup_bytes_per_second Deduplication throughput.",
        "# TYPE bees_volume_dedup_bytes_per_second gauge",
        "# HELP bees_volume_dedup_bytes_total Process-lifetime deduplicated bytes.",
        "# TYPE bees_volume_dedup_bytes_total gauge",
        "# HELP bees_volume_size_bytes Total filesystem data size.",
        "# TYPE bees_volume_size_bytes gauge",
        "# HELP bees_volume_last_update_timestamp_seconds beesstats.txt mtime.",
        "# TYPE bees_volume_last_update_timestamp_seconds gauge",
    ]
    try:
        entries = sorted(srv_root.iterdir()) if srv_root.is_dir() else []
    except OSError:
        entries = []

    for entry in entries:
        try:
            beeshome = entry / ".beeshome"
            read_result = read_regular_text(beeshome / "beesstats.txt")
            if read_result is None:
                continue
            stats_text, stats_mtime = read_result
        except OSError:
            continue

        latest_mtime = stats_mtime
        for aux in ("beeshash.dat", "beescrawl.dat"):
            try:
                latest_mtime = max(latest_mtime, os.lstat(beeshome / aux).st_mtime)
            except OSError:
                pass

        parsed = parse_beesstats(stats_text)
        active = 1 if (now - latest_mtime) <= ACTIVE_WINDOW_SECONDS else 0
        vol_label = escape_label(f"/srv/{entry.name}")
        lbl = f'volume="{vol_label}"'
        lines.extend(
            [
                f"bees_volume_active{{{lbl}}} {active}",
                f"bees_volume_progress_percent{{{lbl}}} "
                f"{parsed['progress_percent']:.2f}",
                f"bees_volume_dedup_bytes_per_second{{{lbl}}} "
                f"{parsed['dedup_bytes_per_second']:.2f}",
                f"bees_volume_dedup_bytes_total{{{lbl}}} "
                f"{parsed['dedup_bytes_total']:.0f}",
                f"bees_volume_size_bytes{{{lbl}}} {parsed['size_bytes']:.0f}",
                f"bees_volume_last_update_timestamp_seconds{{{lbl}}} "
                f"{stats_mtime:.0f}",
            ]
        )
        for bucket, pct in sorted(parsed["buckets"].items()):
            lines.append(
                f'bees_bucket_progress_percent{{{lbl},bucket="'
                f'{escape_label(bucket)}"}} {pct:.2f}'
            )
    return lines


# --- S.M.A.R.T. parser (NVMe + ATA devstat + vendor-accurate LBAs written) ---
def _extract_devstat_written_sectors(data: dict[str, Any]) -> int | None:
    devstat = data.get("ata_device_statistics")
    if not isinstance(devstat, dict):
        return None
    for page in devstat.get("pages", []):
        if not isinstance(page, dict):
            continue
        for row in page.get("table", []):
            if not isinstance(row, dict):
                continue
            if row.get("name") == "Logical Sectors Written":
                val = row.get("value")
                if isinstance(val, int) and val >= 0:
                    return val
    return None


def parse_smartctl_json(data: dict[str, Any]) -> dict[str, Any] | None:
    """Parse smartctl -j -i -H -A -l error -l devstat JSON for one drive."""
    model = str(data.get("model_name") or "").strip()
    if model.lower() in VIRTUAL_MODELS:
        return None
    smart_status = data.get("smart_status")
    if not isinstance(smart_status, dict) or "passed" not in smart_status:
        return None

    dev_info = data.get("device") or {}
    raw_name = str(dev_info.get("name") or "")
    device = Path(raw_name).name if raw_name else "unknown"
    protocol = str(dev_info.get("protocol") or "unknown")
    serial = str(data.get("serial_number") or "").strip()
    raw_lbs = data.get("logical_block_size")
    logical_block_size = (
        raw_lbs if isinstance(raw_lbs, int) and raw_lbs > 0 else 512
    )

    healthy = 1 if smart_status.get("passed") else 0

    temp_c: float | None = None
    temp_obj = data.get("temperature")
    if isinstance(temp_obj, dict) and isinstance(temp_obj.get("current"), (int, float)):
        t_val = float(temp_obj["current"])
        if math.isfinite(t_val):
            temp_c = t_val

    power_on_hours: float | None = None
    pot = data.get("power_on_time")
    if isinstance(pot, dict) and isinstance(pot.get("hours"), (int, float)):
        h_val = float(pot["hours"])
        if math.isfinite(h_val) and h_val >= 0:
            power_on_hours = h_val

    written_bytes: float | None = None
    wear_percent: float | None = None
    errors_total = 0

    nvme_log = data.get("nvme_smart_health_information_log")
    if isinstance(nvme_log, dict):
        duw = nvme_log.get("data_units_written")
        if isinstance(duw, (int, float)) and duw >= 0:
            written_bytes = float(duw) * NVME_DATA_UNIT_BYTES
        pct_used = nvme_log.get("percentage_used")
        if isinstance(pct_used, (int, float)):
            wear_percent = max(0.0, min(100.0, float(pct_used)))
        media_err = nvme_log.get("media_errors")
        if isinstance(media_err, int) and media_err > 0:
            errors_total += media_err
    else:
        # 1. Prefer ATA Device Statistics (exact on WD Red / Elements / modern SATA)
        devstat_sectors = _extract_devstat_written_sectors(data)
        if devstat_sectors is not None:
            written_bytes = float(devstat_sectors) * logical_block_size

        # 2. Inspect ATA SMART attributes (fallback Written, SSD Wear, media errors)
        ata_table = (data.get("ata_smart_attributes") or {}).get("table") or []
        for attr in ata_table:
            if not isinstance(attr, dict):
                continue
            aid = attr.get("id")
            raw_val = (attr.get("raw") or {}).get("value")
            norm_val = attr.get("value")
            if aid == 241 and written_bytes is None and isinstance(raw_val, int):
                if raw_val >= 0:
                    if "sandisk" in model.lower():
                        written_bytes = float(raw_val) * SANDISK_32MIB_BYTES
                    else:
                        written_bytes = float(raw_val) * logical_block_size
            elif aid in ATA_WEAR_ATTR_IDS and wear_percent is None:
                if isinstance(norm_val, int) and 0 <= norm_val <= 100:
                    wear_percent = float(100 - norm_val)
            elif aid in ATA_ERROR_ATTR_IDS and isinstance(raw_val, int) and raw_val > 0:
                errors_total += raw_val

        err_summary = (data.get("ata_smart_error_log") or {}).get("summary") or {}
        err_count = err_summary.get("count")
        if isinstance(err_count, int) and err_count > 0:
            errors_total += err_count

    return {
        "device": device,
        "model": model,
        "protocol": protocol,
        "serial": serial,
        "healthy": healthy,
        "temperature_celsius": temp_c,
        "power_on_hours": power_on_hours,
        "written_bytes": written_bytes,
        "wear_percent": wear_percent,
        "errors_total": errors_total,
    }


def scan_smart_drives(smartctl_bin: str = "smartctl") -> list[dict[str, Any]]:
    """Run smartctl --scan -j and collect parsed S.M.A.R.T. stats for real drives."""
    try:
        scan = subprocess.run(
            [smartctl_bin, "--scan", "-j"],
            capture_output=True,
            text=True,
            timeout=SMARTCTL_TIMEOUT_SECONDS,
            check=False,
        )
        scan_data = json.loads(scan.stdout) if scan.stdout.strip() else {}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []

    results: list[dict[str, Any]] = []
    seen_devices: set[str] = set()
    for entry in scan_data.get("devices") or []:
        if not isinstance(entry, dict):
            continue
        dev_path = str(entry.get("name") or "")
        dev_type = str(entry.get("type") or "")
        if not dev_path or dev_path.startswith("-") or dev_path in seen_devices:
            continue
        seen_devices.add(dev_path)

        cmd = [smartctl_bin, "-j", "-i", "-H", "-A", "-l", "error", "-l", "devstat"]
        if dev_type and dev_type != "scsi" and not dev_type.startswith("-"):
            cmd.extend(["-d", dev_type])
        cmd.extend(["--", dev_path])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=SMARTCTL_TIMEOUT_SECONDS,
                check=False,
            )
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            continue

        parsed = parse_smartctl_json(payload)
        if parsed is not None:
            results.append(parsed)
    return results


def format_smart_lines(drives: list[dict[str, Any]]) -> list[str]:
    lines = [
        "# HELP host_smart_device_info Physical drive metadata.",
        "# TYPE host_smart_device_info gauge",
        "# HELP host_smart_healthy S.M.A.R.T. overall health (1=passed, 0=failed).",
        "# TYPE host_smart_healthy gauge",
        "# HELP host_smart_temperature_celsius Current drive temperature in Celsius.",
        "# TYPE host_smart_temperature_celsius gauge",
        "# HELP host_smart_power_on_hours Total drive power-on hours.",
        "# TYPE host_smart_power_on_hours gauge",
        "# HELP host_smart_written_bytes Vendor-accurate total bytes written.",
        "# TYPE host_smart_written_bytes gauge",
        "# HELP host_smart_wear_percent SSD wear percentage (0=new, 100=worn).",
        "# TYPE host_smart_wear_percent gauge",
        "# HELP host_smart_errors_total Media and S.M.A.R.T. summary error count.",
        "# TYPE host_smart_errors_total gauge",
    ]
    for drive in sorted(drives, key=lambda d: d["device"]):
        dev = escape_label(drive["device"])
        model = escape_label(drive["model"])
        proto = escape_label(drive["protocol"])
        serial = escape_label(drive["serial"])
        dlbl = f'device="{dev}"'
        lines.append(
            f'host_smart_device_info{{{dlbl},model="{model}",'
            f'protocol="{proto}",serial="{serial}"}} 1'
        )
        lines.append(f"host_smart_healthy{{{dlbl}}} {drive['healthy']}")
        if drive["temperature_celsius"] is not None:
            lines.append(
                f"host_smart_temperature_celsius{{{dlbl}}} "
                f"{drive['temperature_celsius']:.1f}"
            )
        if drive["power_on_hours"] is not None:
            lines.append(
                f"host_smart_power_on_hours{{{dlbl}}} {drive['power_on_hours']:.0f}"
            )
        if drive["written_bytes"] is not None:
            lines.append(
                f"host_smart_written_bytes{{{dlbl}}} {drive['written_bytes']:.0f}"
            )
        if drive["wear_percent"] is not None:
            lines.append(
                f"host_smart_wear_percent{{{dlbl}}} {drive['wear_percent']:.1f}"
            )
        lines.append(f"host_smart_errors_total{{{dlbl}}} {drive['errors_total']}")
    return lines


class SmartCache:
    """Thread-safe background cache so /metrics never blocks on smartctl I/O."""

    def __init__(self, enabled: bool, interval_seconds: float) -> None:
        self._enabled = enabled
        self._interval = max(30.0, interval_seconds)
        self._lock = threading.Lock()
        self._drives: list[dict[str, Any]] = []
        self._stop = threading.Event()

    def start(self) -> None:
        if not self._enabled:
            return
        thread = threading.Thread(target=self._loop, daemon=True)
        thread.start()

    def refresh(self) -> None:
        drives = scan_smart_drives()
        with self._lock:
            self._drives = drives

    def _loop(self) -> None:
        while True:
            try:
                self.refresh()
            except Exception as exc:
                print(f"smartctl refresh error: {exc}", flush=True)
            if self._stop.wait(self._interval):
                return

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._drives)


def collect_metrics(
    srv_root: Path,
    smart_drives: list[dict[str, Any]] | None = None,
    now: float | None = None,
) -> str:
    ts = time.time() if now is None else now
    lines = collect_bees_lines(srv_root, ts)
    if smart_drives is not None:
        lines.extend(format_smart_lines(smart_drives))
    return "\n".join(lines) + "\n"


class ExporterServer(ThreadingHTTPServer):
    daemon_threads = True


def make_handler(
    srv_root: Path, smart_cache: SmartCache
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            route = urllib.parse.urlsplit(self.path).path
            if route == "/healthz":
                body = b"ok\n"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if route == "/metrics":
                body = collect_metrics(
                    srv_root=srv_root, smart_drives=smart_cache.snapshot()
                ).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header(
                    "Content-Type", "text/plain; version=0.0.4; charset=utf-8"
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    return Handler


def main() -> None:
    port = int(os.environ.get("PORT", "9634"))
    srv_root = Path(os.environ.get("HOST_SRV_ROOT", "/host/srv"))
    smart_enabled = os.environ.get("ENABLE_SMART", "true").lower() == "true"
    smart_interval = float(os.environ.get("SMART_INTERVAL_SECONDS", "300"))
    smart_cache = SmartCache(enabled=smart_enabled, interval_seconds=smart_interval)
    smart_cache.start()
    server = ExporterServer(("0.0.0.0", port), make_handler(srv_root, smart_cache))
    print(f"host-metrics-exporter listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
