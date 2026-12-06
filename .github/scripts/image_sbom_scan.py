#!/usr/bin/env python3
"""Generate CycloneDX SBOMs for changed container image digests and scan via OSV."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_PATTERN = r"[a-z0-9][a-z0-9._-]*(?:(?:\.[a-z0-9.-]+|:\d+)?/[a-z0-9._/-]+)?"
FULL_IMAGE_RE = re.compile(
    rf"(?<![a-z0-9._/:-])({_REPO_PATTERN}"
    r"(?::[A-Za-z0-9_.-]+)?"
    r"@sha256:[a-f0-9]{64})"
)
REGISTRY_RE = re.compile(
    r"^[+ ]\s*(?:-\s*)?registry:\s+['\"]?"
    r"([a-z0-9][a-z0-9.-]*(?:\.[a-z0-9.-]+|:\d+))['\"]?(?=\s|$|#)"
)
REPOSITORY_RE = re.compile(
    rf"^[+ ]\s*(?:-\s*)?repository:\s+['\"]?({_REPO_PATTERN})['\"]?(?=\s|$|#)"
)
TAG_OR_DIGEST_RE = re.compile(
    r"^\+\s*(?:-\s*)?(?:tag|digest):\s+['\"]?"
    r"([A-Za-z0-9_.@-]*sha256:[a-f0-9]{64})['\"]?(?=\s|$|#)"
)


@dataclass(frozen=True)
class MalwareFinding:
    """Single OpenSSF MAL-* finding detected inside a scanned container SBOM."""

    image: str
    package: str
    advisory_id: str


def validate_non_flag(value: str, label: str) -> str:
    """Ensure a CLI/env value is non-empty and cannot be parsed as an option flag."""
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError(f"Invalid or missing {label}: {value!r}")
    return cleaned


def verify_commits_present(
    base_sha: str, head_sha: str, cwd: Path | None = None
) -> None:
    """Fail fast with a clear error when base or head commit is not fetched."""
    validated_base = validate_non_flag(base_sha, "BASE_SHA")
    validated_head = validate_non_flag(head_sha, "HEAD_SHA")
    missing: list[str] = []
    for label, sha in (("base", validated_base), ("head", validated_head)):
        res = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            missing.append(f"{label}={sha}")
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(
            f"Missing git commit(s) for PR diff ({joined}). "
            "Ensure actions/checkout sets fetch-depth: 0 and "
            "ref: refs/pull/<number>/head."
        )


def extract_images_from_diff(diff_text: str) -> set[str]:
    """Extract added container image digest references from a unified git diff."""
    images: set[str] = set()
    last_registry: str | None = None
    last_repo: str | None = None

    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@")):
            last_registry = None
            last_repo = None
            continue
        registry_match = REGISTRY_RE.search(line)
        if registry_match:
            last_registry = registry_match.group(1)
        repo_match = REPOSITORY_RE.search(line)
        if repo_match:
            repo_val = repo_match.group(1)
            first_segment = repo_val.split("/", 1)[0]
            has_registry = "/" in repo_val and (
                "." in first_segment or ":" in first_segment
            )
            if last_registry and not has_registry:
                last_repo = f"{last_registry}/{repo_val}"
            else:
                last_repo = repo_val
            last_registry = None
        if not line.startswith("+"):
            continue
        tag_match = TAG_OR_DIGEST_RE.search(line)
        if tag_match:
            if last_repo:
                ref = tag_match.group(1)
                if ref.startswith("sha256:"):
                    sep = "@"
                elif ref.startswith("@"):
                    sep = ""
                else:
                    sep = ":"
                images.add(f"{last_repo}{sep}{ref}")
            continue
        for full_match in FULL_IMAGE_RE.finditer(line):
            images.add(full_match.group(1))

    return images


def parse_osv_report(
    report: dict[str, Any], image: str
) -> tuple[set[str], list[MalwareFinding]]:
    """Return unique advisory IDs and OpenSSF MAL-* findings from an OSV report."""
    advisories: set[str] = set()
    malware_findings: list[MalwareFinding] = []

    for result in report.get("results", []):
        for pkg in result.get("packages", []):
            package_name = str(pkg.get("package", {}).get("name", "?"))
            for vuln in pkg.get("vulnerabilities", []):
                advisory_id = str(vuln.get("id", ""))
                if not advisory_id:
                    continue
                advisories.add(advisory_id)
                if advisory_id.startswith("MAL-"):
                    malware_findings.append(
                        MalwareFinding(
                            image=image,
                            package=package_name,
                            advisory_id=advisory_id,
                        )
                    )

    return advisories, malware_findings


def write_step_summary(summary_path: Path, rows: list[str]) -> None:
    """Append a Markdown summary table for scanned container images."""
    with summary_path.open("a", encoding="utf-8") as handle:
        handle.write("\n### Container Image SBOM Scan (Trivy CycloneDX + OSV)\n\n")
        handle.write("| Image | OSV Advisories | Malicious (`MAL-*`) |\n")
        handle.write("| --- | ---: | ---: |\n")
        for row in rows:
            handle.write(row + "\n")


def scan_images(
    images: set[str],
    trivy_image: str,
    osv_image: str,
    summary_path: Path | None,
) -> int:
    """Generate CycloneDX SBOMs via Trivy and scan them via OSV."""
    validated_trivy = validate_non_flag(trivy_image, "TRIVY_IMAGE")
    validated_osv = validate_non_flag(osv_image, "OSV_IMAGE")
    all_malware: list[MalwareFinding] = []
    rows: list[str] = []

    with tempfile.TemporaryDirectory(prefix="image-sboms-") as tmp_dir:
        sbom_dir = Path(tmp_dir)
        for idx, image in enumerate(sorted(images)):
            validated_image = validate_non_flag(image, "image reference")
            print(f"=== Scanning image SBOM: {validated_image} ===")
            sbom_file = f"sbom-{idx}.cdx.json"
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    f"{sbom_dir}:/sboms",
                    validated_trivy,
                    "image",
                    "--format",
                    "cyclonedx",
                    "--output",
                    f"/sboms/{sbom_file}",
                    "--",
                    validated_image,
                ],
                check=True,
            )
            res = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-v",
                    f"{sbom_dir}:/sboms:ro",
                    validated_osv,
                    "scan",
                    "source",
                    "--format",
                    "json",
                    f"--sbom=/sboms/{sbom_file}",
                ],
                capture_output=True,
                text=True,
            )
            if res.returncode == 128 and "No package sources found" in res.stderr:
                sbom_doc = json.loads(
                    (sbom_dir / sbom_file).read_text(encoding="utf-8")
                )
                if isinstance(sbom_doc, dict) and not sbom_doc.get("components"):
                    print(
                        f"Result for {validated_image}: 0 packages in SBOM "
                        "(static/distroless image); 0 OSV advisories, 0 MAL-* findings"
                    )
                    rows.append(f"| `{validated_image}` | 0 | 0 |")
                    continue
            if res.returncode not in (0, 1):
                print(res.stderr, file=sys.stderr)
                return res.returncode
            if res.returncode == 1 and not res.stdout.strip():
                print(
                    f"::error::osv-scanner exited 1 with empty output for "
                    f"{validated_image}: {res.stderr}",
                    file=sys.stderr,
                )
                return 1
            report: dict[str, Any] = (
                json.loads(res.stdout) if res.stdout.strip() else {}
            )
            advisories, image_malware = parse_osv_report(report, validated_image)
            malware_ids = {finding.advisory_id for finding in image_malware}
            all_malware.extend(image_malware)
            rows.append(
                f"| `{validated_image}` | {len(advisories)} | {len(malware_ids)} |"
            )
            print(
                f"Result for {validated_image}: {len(advisories)} OSV advisories, "
                f"{len(malware_ids)} MAL-* malware findings"
            )

    if summary_path is not None:
        write_step_summary(summary_path, rows)

    if all_malware:
        formatted = ", ".join(
            f"{f.image} ({f.package}: {f.advisory_id})" for f in all_malware
        )
        print(
            "BLOCKED: OpenSSF Malicious Packages (MAL-*) detected in container "
            f"image SBOM: {formatted}",
            file=sys.stderr,
        )
        return 1

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("BASE_SHA", ""))
    parser.add_argument("--head", default=os.environ.get("HEAD_SHA", ""))
    parser.add_argument("--trivy-image", default=os.environ.get("TRIVY_IMAGE", ""))
    parser.add_argument("--osv-image", default=os.environ.get("OSV_IMAGE", ""))
    parser.add_argument(
        "--pathspecs",
        nargs="+",
        default=os.environ.get("SBOM_PATHSPECS", "*.yml *.yaml").split(),
    )
    args = parser.parse_args(argv)

    try:
        base_sha = validate_non_flag(args.base, "BASE_SHA")
        head_sha = validate_non_flag(args.head, "HEAD_SHA")
        verify_commits_present(base_sha, head_sha)
        pathspecs = [p for p in args.pathspecs if p] or ["*.yml", "*.yaml"]
        diff = subprocess.check_output(
            [
                "git",
                "diff",
                "--unified=5",
                f"{base_sha}...{head_sha}",
                "--",
                *pathspecs,
            ],
            text=True,
        )
        images = extract_images_from_diff(diff)
        if not images:
            print("No changed container image digests in PR diff; skipping SBOM scan.")
            return 0

        summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
        summary_path = Path(summary_env) if summary_env else None
        return scan_images(images, args.trivy_image, args.osv_image, summary_path)
    except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: Command failed ({exc.returncode}): {exc.cmd}", file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    sys.exit(main())
