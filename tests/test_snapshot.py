import io
import unittest
import urllib.error
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import mock

PATH = Path(__file__).parents[1] / "06-platform/openbao-backups/snapshot/snapshot.py"
SPEC = spec_from_file_location("snapshot", PATH)
MODULE = module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
DIGEST = "a" * 64


class SnapshotRetentionTest(unittest.TestCase):
    def test_keeps_newest_per_uploaded_prefix(self):
        keys = [f"daily/202601{i:02d}T000000Z.snap" for i in range(1, 10)]
        newest = keys[-1]
        plan = MODULE.deletion_plan(
            keys,
            {"daily": {"key": newest, "sha256": DIGEST}},
            required={"daily"},
        )
        self.assertEqual(plan, ["daily/20260101T000000Z.snap", "daily/20260102T000000Z.snap"])

    def test_month_start_and_sunday_require_all_independent_uploads(self):
        now = datetime(2026, 2, 1, tzinfo=timezone.utc)
        self.assertEqual(MODULE.required_prefixes(now), set(MODULE.KEEP))
        keys = [f"{prefix}/2026{i:02d}01T000000Z.snap" for prefix in MODULE.KEEP for i in range(1, 9)]
        proofs = {prefix: {"key": f"{prefix}/20260801T000000Z.snap", "sha256": DIGEST} for prefix in MODULE.KEEP}
        self.assertEqual(len(MODULE.deletion_plan(keys, proofs, required=set(MODULE.KEEP))), 7)

    def test_rejects_partial_upload_bad_checksum_unknown_and_unlisted_proof(self):
        with self.assertRaises(ValueError):
            MODULE.deletion_plan([], {"daily": {"key": "daily/x.snap", "sha256": DIGEST}}, required={"daily", "weekly"})
        with self.assertRaises(ValueError):
            MODULE.deletion_plan(["daily/20260101T000000Z.snap"], {"daily": {"key": "daily/20260101T000000Z.snap", "sha256": "bad"}}, required={"daily"})
        with self.assertRaises(ValueError):
            MODULE.deletion_plan(["daily/latest.snap"], {"daily": {"key": "daily/latest.snap", "sha256": DIGEST}}, required={"daily"})
        with self.assertRaises(ValueError):
            MODULE.deletion_plan(["daily/20260101T000000Z.snap"], {"daily": {"key": "daily/20260102T000000Z.snap", "sha256": DIGEST}}, required={"daily"})

    def test_request_retries_transient_connection_reset(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"ok"

        delays: list[float] = []
        side_effects = [
            ConnectionResetError(104, "Connection reset by peer"),
            urllib.error.HTTPError(
                "http://openbao:8200/v1/auth/kubernetes/login",
                503,
                "Service Unavailable",
                hdrs=None,
                fp=io.BytesIO(b""),
            ),
            FakeResponse(),
        ]
        with mock.patch.object(
            MODULE.urllib.request, "urlopen", side_effect=side_effects
        ) as urlopen:
            result = MODULE._request(
                "http://openbao:8200/v1/auth/kubernetes/login",
                method="POST",
                body={"role": "openbao-snapshot", "jwt": "tok"},
                attempts=4,
                backoff_seconds=1.0,
                sleep=delays.append,
            )
        self.assertEqual(result, b"ok")
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(delays, [1.0, 2.0])

    def test_request_does_not_retry_client_http_errors(self):
        delays: list[float] = []
        err = urllib.error.HTTPError(
            "http://openbao:8200/v1/auth/kubernetes/login",
            403,
            "Forbidden",
            hdrs=None,
            fp=io.BytesIO(b""),
        )
        with mock.patch.object(
            MODULE.urllib.request, "urlopen", side_effect=err
        ) as urlopen:
            with self.assertRaises(urllib.error.HTTPError):
                MODULE._request(
                    "http://openbao:8200/v1/auth/kubernetes/login",
                    method="POST",
                    attempts=4,
                    backoff_seconds=1.0,
                    sleep=delays.append,
                )
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(delays, [])


if __name__ == "__main__":
    unittest.main()
