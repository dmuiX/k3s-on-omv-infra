#!/usr/bin/env python3
"""Generate CycloneDX SBOMs for changed container image digests and scan via OSV."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

FULL_IMAGE_RE = re.compile(
    r"([a-z0-9][a-z0-9.-]*(?:\.[a-z0-9.-]+|:\d+)/"
    r"[a-z0-9._/-]+(?:[:@][^\s'\",}]+)?@sha256:[a-f0-9]{64})"
)
REGISTRY_RE = re.compile(
    r"registry:\s*['\"]?([a-z0-9][a-z0-9.-]*(?:\.[a-z0-9.-]+|:\d+))['\"]?"
)
REPOSITORY_RE = re.compile(
    r"repository:\s*['\"]?([a-z0-9][a-z0-9.-]*(?:\.[a-z0-9.-]+|:\d+)?/"
    r"[a-z0-9._/-]+)['\"]?"
)
TAG_OR_DIGEST_RE = re.compile(
    r"(?:tag|digest):\s*['\"]?([^\s'\"]*@?sha256:[a-f0-9]{64})['\"]?"
)


def verify_commits_present(
    base_sha: str, head_sha: str, cwd: Path | None = None
) -> None:
    """Fail fast with a clear error when base or head commit is not fetched."""
    missing: list[str] = []
    for label, sha in (("base", base_sha), ("head", head_sha)):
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
        if line.startswith("+++") or line.startswith("---"):
            last_registry = None
            last_repo = None
            continue
        m_reg = REGISTRY_RE.search(line)
        if m_reg and not line.startswith("-"):
            last_registry = m_reg.group(1)
        m_repo = REPOSITORY_RE.search(line)
        if m_repo and not line.startswith("-"):
            repo_val = m_repo.group(1)
            first_seg = repo_val.split("/", 1)[0]
            if last_registry and "." not in first_seg and ":" not in first_seg:
                last_repo = f"{last_registry}/{repo_val}"
            else:
                last_repo = repo_val
                last_registry = None
        if not line.startswith("+"):
            continue
        for match in FULL_IMAGE_RE.finditer(line):
            images.add(match.group(1))
        m_tag = TAG_OR_DIGEST_RE.search(line)
        if m_tag and last_repo:
            ref = m_tag.group(1)
            if ref.startswith("sha256:"):
                sep = "@"
            elif ref.startswith("@"):
                sep = ""
            else:
                sep = ":"
            images.add(f"{last_repo}{sep}{ref}")

    return images


def parse_osv_report(
    report: dict[str, Any], image: str
) -> tuple[set[str], list[tuple[str, str, str]]]:
    """Return unique advisory IDs and (image, package, MAL-*) findings."""
    vulns: set[str] = set()
    mal_found: list[tuple[str, str, str]] = []

    for result in report.get("results", []):
        for pkg in result.get("packages", []):
            pname = str(pkg.get("package", {}).get("name", "?"))
            for vuln in pkg.get("vulnerabilities", []):
                vid = str(vuln.get("id", ""))
                if not vid:
                    continue
                vulns.add(vid)
                if vid.startswith("MAL-"):
                    mal_found.append((image, pname, vid))

    return vulns, mal_found


def scan_images(
    images: set[str],
    trivy_image: str,
    osv_image: str,
    summary_path: Path | None,
) -> int:
    """Generate CycloneDX SBOMs via Trivy and scan them via OSV."""
    sbom_dir = Path("/tmp/image-sboms")
    sbom_dir.mkdir(parents=True, exist_ok=True)
    mal_found: list[tuple[str, str, str]] = []
    rows: list[str] = []

    for idx, img in enumerate(sorted(images)):
        if img.startswith("-"):
            raise ValueError(f"Refusing invalid image reference: {img}")
        print(f"=== Scanning image SBOM: {img} ===")
        sbom_file = f"sbom-{idx}.cdx.json"
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{sbom_dir}:/sboms",
                trivy_image,
                "image",
                "--format",
                "cyclonedx",
                "--output",
                f"/sboms/{sbom_file}",
                "--",
                img,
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
                osv_image,
                "scan",
                "source",
                "--format",
                "json",
                f"--sbom=/sboms/{sbom_file}",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode not in (0, 1):
            print(res.stderr, file=sys.stderr)
            return res.returncode
        report: dict[str, Any] = json.loads(res.stdout) if res.stdout.strip() else {}
        vulns, img_mal = parse_osv_report(report, img)
        mal_ids = {vid for _, _, vid in img_mal}
        mal_found.extend(img_mal)
        rows.append(f"| `{img}` | {len(vulns)} | {len(mal_ids)} |")
        print(
            f"Result for {img}: {len(vulns)} OSV advisories, "
            f"{len(mal_ids)} MAL-* malware findings"
        )

    if summary_path is not None:
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write("\n### Container Image SBOM Scan (Trivy CycloneDX + OSV)\n\n")
            fh.write("| Image | OSV Advisories | Malicious (`MAL-*`) |\n")
            fh.write("| --- | ---: | ---: |\n")
            for row in rows:
                fh.write(row + "\n")

    if mal_found:
        print(
            "BLOCKED: OpenSSF Malicious Packages (MAL-*) detected in container "
            f"image SBOM: {mal_found}",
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

    if not args.base or not args.head:
        print("BASE_SHA and HEAD_SHA are required.", file=sys.stderr)
        return 2

    verify_commits_present(args.base, args.head)
    diff = subprocess.check_output(
        [
            "git",
            "diff",
            "--unified=5",
            f"{args.base}...{args.head}",
            "--",
            *args.pathspecs,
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


if __name__ == "__main__":
    sys.exit(main())
