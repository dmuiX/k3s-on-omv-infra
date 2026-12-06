"""Focused unit and contract tests for the shared security workflow."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "image_sbom_scan.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "workflow-security.yml"


def _load_scan_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("image_sbom_scan", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["image_sbom_scan"] = module
    spec.loader.exec_module(module)
    return module


SCAN = _load_scan_module()


class ImageSbomScanUnitTest(unittest.TestCase):
    def test_extracts_full_dockerhub_and_split_digest_refs(self) -> None:
        digest_a = "a" * 64
        digest_b = "b" * 64
        digest_c = "c" * 64
        digest_d = "d" * 64
        digest_e = "e" * 64
        digest_f = "f" * 64
        digest_old = "0" * 64
        diff = "\n".join(
            [
                "--- a/values.yaml",
                "+++ b/values.yaml",
                "@@ -1,10 +1,12 @@",
                f"-  image: ghcr.io/org/old:v1@sha256:{digest_old}",
                f"+  image: ghcr.io/org/app:v2@sha256:{digest_a}",
                f"+  helper: python:3.15.2-slim-trixie@sha256:{digest_d}",
                f"+  cluster: rancher/k3s:v1.37.2-k3s1@sha256:{digest_e}",
                "   registry: ghcr.io",
                "   repository: org/split-app",
                f"+  digest: sha256:{digest_b}",
                "   repository: python",
                f"+  digest: sha256:{digest_f}",
                "   repository: https://charts.example.invalid",
                f"+  image: ghcr.io/org/tag:v1@sha256:{digest_a}",
                (
                    f"+  evil: ghcr.io/org/app:v2@sha256:{digest_a}"
                    f" # digest: sha256:{digest_old}"
                ),
                f"+  url: https://ghcr.io/org/not-an-image@sha256:{digest_old}",
                "@@ -200,4 +202,4 @@",
                f"+  digest: sha256:{digest_old}",
                "--- a/other.yaml",
                "+++ b/other.yaml",
                "@@ -1,5 +1,5 @@",
                "   repository: docker.io/library/nginx",
                f"+  tag: 1.27@sha256:{digest_c}",
            ]
        )
        found = SCAN.extract_images_from_diff(diff)
        self.assertEqual(
            found,
            {
                f"ghcr.io/org/app:v2@sha256:{digest_a}",
                f"ghcr.io/org/tag:v1@sha256:{digest_a}",
                f"python:3.15.2-slim-trixie@sha256:{digest_d}",
                f"rancher/k3s:v1.37.2-k3s1@sha256:{digest_e}",
                f"ghcr.io/org/split-app@sha256:{digest_b}",
                f"docker.io/library/nginx:1.27@sha256:{digest_c}",
                f"python@sha256:{digest_f}",
            },
        )

    def test_validate_non_flag_rejects_empty_and_flag_values(self) -> None:
        self.assertEqual(SCAN.validate_non_flag("abc123", "BASE_SHA"), "abc123")
        for bad in ("", "   ", "--evil", "-v"):
            with self.assertRaises(ValueError):
                SCAN.validate_non_flag(bad, "TRIVY_IMAGE")

    def test_verify_commits_present_reports_missing_commit_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(
                ["git", "config", "user.email", "ci@example.invalid"],
                cwd=repo,
                check=True,
            )
            subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()

            SCAN.verify_commits_present(head, head, cwd=repo)

            missing_sha = "f" * 40
            with self.assertRaises(RuntimeError) as ctx:
                SCAN.verify_commits_present(head, missing_sha, cwd=repo)
            self.assertIn(f"head={missing_sha}", str(ctx.exception))
            self.assertIn("refs/pull/<number>/head", str(ctx.exception))

    def test_parse_osv_report_separates_advisories_and_malware(self) -> None:
        image = "ghcr.io/org/app@sha256:" + "a" * 64
        report: dict[str, Any] = {
            "results": [
                {
                    "packages": [
                        {
                            "package": {"name": "good-pkg"},
                            "vulnerabilities": [{"id": "GHSA-1234-5678-9012"}],
                        },
                        {
                            "package": {"name": "evil-pkg"},
                            "vulnerabilities": [{"id": "MAL-2026-0001"}],
                        },
                    ]
                }
            ]
        }
        vulns, mal = SCAN.parse_osv_report(report, image)
        self.assertEqual(vulns, {"GHSA-1234-5678-9012", "MAL-2026-0001"})
        self.assertEqual(
            mal,
            [
                SCAN.MalwareFinding(
                    image=image, package="evil-pkg", advisory_id="MAL-2026-0001"
                )
            ],
        )

    def test_scan_images_allows_empty_sbom_exit_128_and_fails_closed_otherwise(
        self,
    ) -> None:
        import json
        from unittest import mock

        image = "docker.io/library/busybox:1.37.0@sha256:" + "a" * 64
        trivy = "ghcr.io/aquasecurity/trivy@sha256:" + "b" * 64
        osv = "ghcr.io/google/osv-scanner@sha256:" + "c" * 64

        def make_runner(sbom_payload: dict[str, Any]) -> Any:
            def _fake_run(
                cmd: list[str], **_kwargs: Any
            ) -> subprocess.CompletedProcess[str]:
                if "trivy" in " ".join(cmd):
                    mount = next(arg for arg in cmd if arg.endswith(":/sboms"))
                    sbom_dir = Path(mount.removesuffix(":/sboms"))
                    (sbom_dir / "sbom-0.cdx.json").write_text(
                        json.dumps(sbom_payload), encoding="utf-8"
                    )
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout="", stderr=""
                    )
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=128,
                    stdout="",
                    stderr="No package sources found, --help for usage information.\n",
                )

            return _fake_run

        with tempfile.TemporaryDirectory() as tmp_dir:
            summary = Path(tmp_dir) / "summary.md"
            with mock.patch.object(
                SCAN.subprocess, "run", side_effect=make_runner({"components": []})
            ):
                rc = SCAN.scan_images([image], trivy, osv, summary)
            self.assertEqual(rc, 0)
            self.assertIn(f"| `{image}` | 0 | 0 |", summary.read_text(encoding="utf-8"))

        with mock.patch.object(
            SCAN.subprocess,
            "run",
            side_effect=make_runner({"components": [{"name": "openssl"}]}),
        ):
            rc = SCAN.scan_images([image], trivy, osv, None)
        self.assertEqual(rc, 128)


class WorkflowSecurityContractTest(unittest.TestCase):
    def _load_workflow(self) -> dict[Any, Any]:
        loaded = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded

    def test_manifest_image_scan_checks_out_pr_head_ref_with_full_history(self) -> None:
        workflow = self._load_workflow()
        steps = workflow["jobs"]["manifest-image-scan"]["steps"]
        checkout = steps[0]
        self.assertTrue(str(checkout["uses"]).startswith("actions/checkout@"))
        with_cfg = checkout["with"]
        self.assertEqual(
            with_cfg.get("ref"),
            "refs/pull/${{ github.event.pull_request.number }}/head",
        )
        self.assertEqual(with_cfg.get("fetch-depth"), 0)
        self.assertIs(with_cfg.get("persist-credentials"), False)

    def test_reusable_workflow_exposes_expected_inputs_and_actionlint(self) -> None:
        workflow = self._load_workflow()
        # PyYAML parses unquoted "on:" as boolean True under YAML 1.1.
        triggers = workflow.get("on", workflow.get(True, {}))
        inputs = triggers["workflow_call"]["inputs"]
        for expected in (
            "allow-no-lockfiles",
            "upload-sarif",
            "zizmor-advanced-security",
            "enable-actionlint",
            "enable-guarddog",
            "enable-manifest-image-scan",
            "sbom-pathspecs",
            "scripts-ref",
        ):
            self.assertIn(expected, inputs)
        self.assertIn("actionlint", workflow["jobs"])
        self.assertIs(inputs["enable-manifest-image-scan"].get("default"), False)
        self.assertEqual(inputs["scripts-ref"].get("default"), "")
        zizmor_perms = workflow["jobs"]["zizmor"]["permissions"]
        self.assertEqual(zizmor_perms.get("actions"), "read")
        zizmor_steps = workflow["jobs"]["zizmor"]["steps"]
        upload_steps = [
            step
            for step in zizmor_steps
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        self.assertEqual(len(upload_steps), 1)
        self.assertEqual(upload_steps[0]["with"].get("name"), "zizmor-sarif")
        prepare_step = next(
            step
            for step in zizmor_steps
            if step.get("name") == "Prepare zizmor SARIF artifact"
        )
        self.assertIn(
            "zizmor-wheel/unpacked/zizmor-*.data/scripts/zizmor",
            str(prepare_step.get("run", "")),
        )
        concurrency_group = str(workflow.get("concurrency", {}).get("group", ""))
        self.assertNotEqual(
            concurrency_group,
            "${{ github.workflow }}-${{ github.ref }}",
            "Reusable workflow must isolate its concurrency group from callers",
        )
        self.assertTrue(concurrency_group.startswith("reusable-workflow-security-"))
        actionlint_step = workflow["jobs"]["actionlint"]["steps"][1]
        self.assertNotIn("files", actionlint_step.get("with", {}))
        guarddog_run = str(workflow["jobs"]["guarddog"]["steps"][2]["run"])
        self.assertIn("guarddog==", guarddog_run)
        self.assertIn(' -- "$REQ_FILE"', guarddog_run)
        raw = WORKFLOW_PATH.read_text(encoding="utf-8")
        # Under workflow_call triggered by a PR, github.event_name is 'pull_request',
        # never 'workflow_call'. Guard against accidental SARIF uploads in callers.
        self.assertNotIn("github.event_name != 'workflow_call'", raw)

    def test_auto_tag_workflow_is_main_only_and_least_privilege(self) -> None:
        tag_path = REPO_ROOT / ".github" / "workflows" / "tag-workflow-security.yml"
        workflow = yaml.safe_load(tag_path.read_text(encoding="utf-8"))
        assert isinstance(workflow, dict)
        triggers = workflow.get("on", workflow.get(True, {}))
        assert isinstance(triggers, dict)
        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertIn(
            ".github/workflows/workflow-security.yml", triggers["push"]["paths"]
        )
        self.assertIn(".github/scripts/**", triggers["push"]["paths"])
        self.assertEqual(workflow.get("permissions"), {"contents": "read"})
        tag_job = workflow["jobs"]["tag"]
        self.assertEqual(tag_job.get("if"), "github.ref == 'refs/heads/main'")
        self.assertEqual(tag_job.get("permissions"), {"contents": "write"})


if __name__ == "__main__":
    unittest.main()
