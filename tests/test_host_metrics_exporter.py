"""Unit tests for the read-only host-metrics-exporter (bees + reboot-required)."""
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


def load_exporter() -> types.ModuleType:
    docs = list(yaml.safe_load_all(MANIFEST.read_text(encoding="utf-8")))
    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    mod = types.ModuleType("host_metrics_exporter")
    sys.modules["host_metrics_exporter"] = mod
    exec(compile(cm["data"]["exporter.py"], str(MANIFEST), "exec"), mod.__dict__)
    return mod


EXPORTER = load_exporter()

WYSE_SAMPLE = """TOTAL:
\tdedup_bytes=123456789012 hash_insert=42
RATES:
\tdedup_bytes=2.5e+06 hash_insert=1.2
PROGRESS:
extsz   datasz  point gen_min gen_max this cycle start tm_left   next cycle ETA
----- -------- ------ ------- ------- ---------------- ------- ----------------
 128K 500.000M 500000       0    4843 2026-10-13 23:35       -                -
  max   1.000T 250000       0    4843 2026-10-13 23:35   1y 9w 2028-02-16 02:25
total   1.000T        gen_now   26233                  updated 2026-12-08 06:05
"""

OMV_IDLE_SAMPLE = """TOTAL:
\tdedup_bytes=9876543210
RATES:
\tdedup_bytes=0
PROGRESS:
extsz   datasz  point gen_min gen_max this cycle start tm_left   next cycle ETA
----- -------- ------ ------- ------- ---------------- ------- ----------------
  max   2.000T 000000   81951   81952 2026-12-08 12:13       -             idle
total   2.000T        gen_now   81952                  updated 2026-12-08 12:13
"""


class HostMetricsExporterTest(unittest.TestCase):
    def test_parse_mid_crawl_and_idle_beesstats(self) -> None:
        wyse = EXPORTER.parse_beesstats(WYSE_SAMPLE)
        self.assertAlmostEqual(wyse["progress_percent"], 25.01, places=1)
        self.assertEqual(wyse["dedup_bytes_total"], 123456789012.0)
        self.assertEqual(wyse["dedup_bytes_per_second"], 2.5e6)
        self.assertEqual(wyse["size_bytes"], 1024.0**4)

        omv = EXPORTER.parse_beesstats(OMV_IDLE_SAMPLE)
        self.assertEqual(omv["progress_percent"], 100.0)
        self.assertEqual(omv["size_bytes"], 2.0 * 1024.0**4)

    def test_collect_metrics_reports_active_paused_and_reboot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv = root / "srv"
            run = root / "run"
            run.mkdir()
            (run / "reboot-required").write_text("*** System restart required ***\n")

            vol_active = srv / "14tb_backup/.beeshome"
            vol_active.mkdir(parents=True)
            stats_a = vol_active / "beesstats.txt"
            stats_a.write_text(WYSE_SAMPLE, encoding="utf-8")

            vol_paused = srv / "backup/.beeshome"
            vol_paused.mkdir(parents=True)
            stats_p = vol_paused / "beesstats.txt"
            stats_p.write_text(OMV_IDLE_SAMPLE, encoding="utf-8")
            old_ts = 1_700_000_000.0
            os.utime(stats_p, (old_ts, old_ts))

            now = stats_a.stat().st_mtime + 60.0
            out = EXPORTER.collect_metrics(srv_root=srv, run_root=run, now=now)
            self.assertIn("host_reboot_required 1", out)
            self.assertIn('bees_volume_active{volume="/srv/14tb_backup"} 1', out)
            self.assertIn('bees_volume_active{volume="/srv/backup"} 0', out)
            self.assertIn('bees_volume_progress_percent{volume="/srv/backup"} 100.00', out)


if __name__ == "__main__":
    unittest.main()
