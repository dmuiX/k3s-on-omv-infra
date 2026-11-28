# Supply-Chain Security & CI Scanning

This document describes what security checks run in this repository, when they execute, and why specific scanners are included or intentionally omitted.

## Lifecycle: When Each Check Runs

1. **Release Cooldown (Day 0–3):** `.github/dependabot.yml` enforces `cooldown.default-days: 3`, delaying automated GitHub Actions PRs by 3 days so newly published compromised releases can be flagged or yanked upstream first.
2. **Pull Request (`on: pull_request` → `main`):** Security workflows run on the PR head commit before merge whenever `.github/workflows/**` or `tests/requirements-ci.txt` changes.
3. **Merge to `main` (`on: push` → `main`):** Security workflows run again on `main` and update GitHub **Security → Code scanning** (SARIF).

## Active Scanners

| Scanner | Workflow / Source | Trigger | Scope | Fails CI on Findings? | Code Scanning (SARIF) |
| --- | --- | --- | --- | --- | --- |
| **zizmor** | `.github/workflows/workflow-security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual on `.github/workflows/**` or `tests/requirements-ci.txt` | `.github/workflows/**` (SHA pinning, template injection, permissions) | Yes | Yes (public repo) |
| **osv-scanner** | `.github/workflows/workflow-security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual on `.github/workflows/**` or `tests/requirements-ci.txt` | `tests/requirements-ci.txt` and `.github/workflows/*.yml` against OSV.dev + OpenSSF Malicious Packages (`MAL-*`) | Yes (`fail-on-vuln: true`) | Yes (public repo) |
| **GuardDog** | `.github/workflows/workflow-security.yml` | PR, `push` to `main`, daily `03:17 UTC`, manual on `.github/workflows/**` or `tests/requirements-ci.txt` | Heuristic malware analysis on PyPI dependencies in `tests/requirements-ci.txt` | Yes | Logs |
| **Socket Security** | GitHub App | Every PR, `push` to `main`, daily `03:17 UTC`, manual | Supply-chain risk signals | PR status check | Socket Dashboard |
| **GitGuardian** | GitHub App | Every PR, `push` to `main`, daily `03:17 UTC`, manual | Secret leak detection | PR status check | GitGuardian Dashboard |

## Why Certain Scanners Are Not Used Here

- **No `trivy fs` (`--vuln-type library`):** `tests/requirements-ci.txt` is the only package manifest in this repository and is already scanned on every change by `osv-scanner` (with `fail-on-vuln: true`, covering both CVEs and OpenSSF `MAL-*` malware advisories). Adding `trivy fs` would duplicate the exact same lockfile CVE lookup without adding malware coverage.
- **No npm GuardDog scan:** This repository contains no `package.json` / `package-lock.json`.
- **Why GuardDog runs under `--python 3.12`:** The `guarddog` CLI is executed isolated via `uvx --python 3.12` because its native dependencies (`semgrep`, `yara-python`, `pygit2`) require prebuilt wheels on Python 3.12.

## Scheduled Scans

All workflow and dependency security scans also run daily at `03:17 UTC` (`schedule: cron: "17 3 * * *"`) and on manual `workflow_dispatch` so newly disclosed CVEs or malicious packages (`MAL-*`) are caught even without new commits.
