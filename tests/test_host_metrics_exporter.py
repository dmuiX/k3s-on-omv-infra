"""Unit tests for the read-only host-metrics-exporter (bees deduplication)."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "10-victoria-metrics/resources/host-metrics-exporter.yaml"
EXPORTER_SRC = ROOT / "images/host-metrics-exporter/exporter.py"


def load_exporter() -> types.ModuleType:
    mod = types.ModuleType("host_metrics_exporter")
    sys.modules["host_metrics_exporter"] = mod
    src = EXPORTER_SRC.read_text(encoding="utf-8")
    exec(compile(src, str(EXPORTER_SRC), "exec"), mod.__dict__)
    return mod


EXPORTER = load_exporter()

WYSE_SAMPLE = """TOTAL:
\tdedup_bytes=123456789012 hash_insert=42
RATES:
\tdedup_bytes=2.5e+06 hash_insert=1.2
extsz   datasz  point gen_min gen_max this cycle start tm_left   next cycle ETA
----- -------- ------ ------- ------- ---------------- ------- ----------------
  max   1.000T 250000       0    4843 2026-10-13 23:35   1y 9w 2028-02-16 02:25
  32M 500.000G 500000       0    4843 2026-10-13 23:35  1y 40w 2028-09-19 10:05
 128K 500.000M 500000       0    4843 2026-10-13 23:35       -                -
total   1.500T        gen_now   26233                  updated 2026-12-08 06:05
"""

OMV_IDLE_SAMPLE = """TOTAL:
\tdedup_bytes=9876543210
RATES:
\tdedup_bytes=1e999
extsz   datasz  point gen_min gen_max this cycle start tm_left   next cycle ETA
----- -------- ------ ------- ------- ---------------- ------- ----------------
  max   2.000T 000000   81951   81952 2026-12-08 12:13       -             idle
total   2.000T        gen_now   81952                  updated 2026-12-08 12:13
"""


class HostMetricsExporterTest(unittest.TestCase):
    def test_parse_mid_crawl_and_idle_beesstats_with_buckets(self) -> None:
        wyse = EXPORTER.parse_beesstats(WYSE_SAMPLE)
        self.assertAlmostEqual(wyse["progress_percent"], 33.21, places=2)
        self.assertEqual(wyse["dedup_bytes_total"], 123456789012.0)
        self.assertEqual(wyse["dedup_bytes_per_second"], 2.5e6)
        self.assertEqual(wyse["buckets"]["max"], 25.0)
        self.assertEqual(wyse["buckets"]["32M"], 50.0)
        self.assertEqual(wyse["buckets"]["128K"], 50.0)

        omv = EXPORTER.parse_beesstats(OMV_IDLE_SAMPLE)
        self.assertEqual(omv["progress_percent"], 100.0)
        self.assertEqual(omv["dedup_bytes_per_second"], 0.0)  # inf guarded
        self.assertEqual(omv["buckets"]["max"], 100.0)

    def test_collect_metrics_reports_buckets_and_skips_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv = Path(tmp) / "srv"
            vol_active = srv / "14tb_backup/.beeshome"
            vol_active.mkdir(parents=True)
            stats_a = vol_active / "beesstats.txt"
            stats_a.write_text(WYSE_SAMPLE, encoding="utf-8")

            vol_sym = srv / "symlink_vol/.beeshome"
            vol_sym.mkdir(parents=True)
            os.symlink(stats_a, vol_sym / "beesstats.txt")

            now = stats_a.stat().st_mtime + 60.0
            out = EXPORTER.collect_metrics(srv_root=srv, now=now)
            self.assertIn('bees_volume_active{volume="/srv/14tb_backup"} 1', out)
            self.assertIn(
                'bees_bucket_progress_percent{volume="/srv/14tb_backup",bucket="max"} '
                "25.00",
                out,
            )
            self.assertNotIn("symlink_vol", out)

    def test_daemonset_uses_pinned_ghcr_image_and_retires_smartctl_exporter(
        self,
    ) -> None:
        docs = list(yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")))
        ds = next(d for d in docs if d["kind"] == "DaemonSet")
        container = ds["spec"]["template"]["spec"]["containers"][0]
        self.assertTrue(
            container["image"].startswith(
                "ghcr.io/dmuix/host-metrics-exporter@sha256:"
            )
        )
        mounts = {m["mountPath"] for m in container["volumeMounts"]}
        self.assertNotIn("/host/run", mounts)
        self.assertEqual(mounts, {"/host/srv", "/dev"})
        self.assertFalse(
            (ROOT / "10-victoria-metrics/resources/smartctl-exporter.yaml").exists()
        )

    def test_systemd_exporter_and_host_journal_collector_are_non_root(self) -> None:
        systemd_path = ROOT / "10-victoria-metrics/resources/systemd-exporter.yaml"
        systemd_docs = list(yaml.safe_load_all(systemd_path.read_text("utf-8")))
        systemd_ds = next(d for d in systemd_docs if d["kind"] == "DaemonSet")
        pod_sc = systemd_ds["spec"]["template"]["spec"]["securityContext"]
        self.assertIs(pod_sc["runAsNonRoot"], True)
        self.assertEqual(pod_sc["runAsUser"], 65534)
        c0 = systemd_ds["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("@sha256:", c0["image"])
        self.assertIs(c0["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(
            {m["mountPath"] for m in c0["volumeMounts"]},
            {"/var/run/dbus/system_bus_socket"},
        )

        journal_path = (
            ROOT / "12-victoria-logs-collector/resources/host-journal-collector.yaml"
        )
        journal_docs = list(yaml.safe_load_all(journal_path.read_text("utf-8")))
        journal_ds = next(d for d in journal_docs if d["kind"] == "DaemonSet")
        j_pod_sc = journal_ds["spec"]["template"]["spec"]["securityContext"]
        self.assertIs(j_pod_sc["runAsNonRoot"], True)
        self.assertEqual(j_pod_sc["runAsUser"], 65534)
        self.assertEqual(j_pod_sc["runAsGroup"], 999)
        self.assertEqual(j_pod_sc["supplementalGroups"], [999])
        jc0 = journal_ds["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("@sha256:", jc0["image"])
        self.assertIs(jc0["securityContext"]["readOnlyRootFilesystem"], True)

        authz = (ROOT / "11-victoria-logs/resources/authorization.yaml").read_text(
            "utf-8"
        )
        self.assertIn(
            "cluster.local/ns/victoria-logs-collector/sa/host-journal-collector", authz
        )

    def test_smartctl_json_parser_handles_wd_devstat_sandisk_nvme_and_virtual(
        self,
    ) -> None:
        img_exporter = ROOT / "images/host-metrics-exporter/exporter.py"
        mod = types.ModuleType("host_metrics_exporter_image")
        sys.modules["host_metrics_exporter_image"] = mod
        src = img_exporter.read_text("utf-8")
        exec(compile(src, str(img_exporter), "exec"), mod.__dict__)

        # 1. WD Red Plus (devstat Logical Sectors Written -> 43.52 TiB)
        wd = mod.parse_smartctl_json(
            {
                "device": {"name": "/dev/sde", "protocol": "ATA"},
                "model_name": "WDC WD80EFBX-68AZZN0",
                "serial_number": "WD-TEST-0001",
                "logical_block_size": 512,
                "smart_status": {"passed": True},
                "temperature": {"current": 33},
                "power_on_time": {"hours": 10673},
                "ata_device_statistics": {
                    "pages": [
                        {
                            "table": [
                                {
                                    "name": "Logical Sectors Written",
                                    "value": 93458388592,
                                }
                            ]
                        }
                    ]
                },
                "ata_smart_error_log": {"summary": {"count": 3}},
            }
        )
        assert wd is not None
        self.assertEqual(wd["device"], "sde")
        self.assertEqual(wd["healthy"], 1)
        self.assertEqual(wd["temperature_celsius"], 33.0)
        self.assertAlmostEqual(wd["written_bytes"] / (1024**4), 43.52, places=2)
        self.assertEqual(wd["errors_total"], 3)

        # 2. SanDisk SSD (id=241 in 32 MiB units -> 0.25 TiB)
        sandisk = mod.parse_smartctl_json(
            {
                "device": {"name": "/dev/sda", "protocol": "ATA"},
                "model_name": "SanDisk SD6SB1M128G1002",
                "logical_block_size": 512,
                "smart_status": {"passed": True},
                "ata_smart_attributes": {
                    "table": [
                        {"id": 241, "raw": {"value": 8312}, "value": 100},
                        {"id": 233, "raw": {"value": 32863}, "value": 97},
                    ]
                },
            }
        )
        assert sandisk is not None
        self.assertAlmostEqual(sandisk["written_bytes"] / (1024**4), 0.25, places=2)
        self.assertEqual(sandisk["wear_percent"], 3.0)

        # 3. Samsung 970 EVO NVMe
        nvme = mod.parse_smartctl_json(
            {
                "device": {"name": "/dev/nvme0", "protocol": "NVMe"},
                "model_name": "Samsung SSD 970 EVO 1TB",
                "smart_status": {"passed": True},
                "temperature": {"current": 53},
                "power_on_time": {"hours": 4500},
                "nvme_smart_health_information_log": {
                    "data_units_written": 20000000,
                    "percentage_used": 4,
                    "media_errors": 2,
                },
            }
        )
        assert nvme is not None
        self.assertEqual(nvme["written_bytes"], 20000000 * 512000)
        self.assertEqual(nvme["wear_percent"], 4.0)
        self.assertEqual(nvme["errors_total"], 2)

        # 4. Longhorn virtual disk skipped
        self.assertIsNone(
            mod.parse_smartctl_json(
                {
                    "device": {"name": "/dev/sdg", "protocol": "SCSI"},
                    "model_name": "IET VIRTUAL-DISK",
                    "smart_status": {"passed": True},
                }
            )
        )


if __name__ == "__main__":
    unittest.main()
