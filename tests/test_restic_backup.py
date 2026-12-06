"""Behavioral and contract tests for charts/restic-backup."""

from __future__ import annotations

from collections.abc import Callable
import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest

import yaml

from workload_contracts import Document

INFRA = Path(__file__).resolve().parents[1]
CHART = INFRA / "charts/restic-backup"
CI_DEPS = INFRA / "tests/ci-dependencies.json"
RESTIC_PIN = (
    "docker.io/restic/restic:0.20.0@sha256:"
    "93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a"
)


def direct_values() -> dict[str, Any]:
    return {
        "name": "sample-direct-backup",
        "namespace": "sample-app",
        "schedule": "30 2 * * *",
        "repository": {
            "type": "local",
            "host": "sample-app",
            "local": {"claimName": "sample-repo-pvc"},
            "passwordSecret": {"name": "sample-repo-secret", "key": "password"},
        },
        "source": {
            "mode": "direct",
            "claimName": "sample-data-pvc",
            "readOnly": True,
        },
        "restoreTest": {
            "scratch": {"type": "emptyDir", "emptyDirSizeLimit": "128Mi"},
            "verify": {
                "mode": "files",
                "files": {"required": ["state.json", "nested/config.txt"]},
            },
        },
        "retention": {
            "pendingTag": "restic-backup-pending",
            "tags": ["sample-app"],
            "pruneEnabled": True,
            "keepDaily": 3,
            "keepWeekly": 0,
        },
        "networkPolicy": {"enabled": True, "ambient": False},
    }


def render_chart(values: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "irrelevant-release", str(CHART), "-f", "-"],
        input=yaml.safe_dump(values),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def render_docs(values: dict[str, Any]) -> list[Document]:
    result = render_chart(values)
    if result.returncode != 0:
        raise AssertionError(
            f"helm template failed ({result.returncode}): {result.stderr}"
        )
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


def scripts_from_docs(docs: list[Document]) -> dict[str, str]:
    (cm,) = [
        d
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-scripts")
    ]
    data = cm["data"]
    assert isinstance(data, dict)
    return {str(k): str(v) for k, v in data.items()}


def pinned_tool(testcase: unittest.TestCase, name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        testcase.fail(f"offline fixture requires the CI-pinned {name} in PATH")
    return executable


def victoria_values(verify_mode: str) -> dict[str, Any]:
    is_logs = verify_mode == "victoria-logs"
    port = 9428 if is_logs else 8428
    source_mode = "victoria-logs-snapshot" if is_logs else "victoria-snapshot"
    victoria_cfg: dict[str, Any] = {
        "apiUrl": f"http://{verify_mode}.{verify_mode}.svc:{port}",
    }
    if is_logs:
        victoria_cfg["createPath"] = "/internal/partition/snapshot/create"
        victoria_cfg["deletePath"] = "/internal/partition/snapshot/delete"
    return {
        "name": f"{verify_mode}-backup",
        "namespace": verify_mode,
        "schedule": "20 3 * * *",
        "repository": {
            "type": "local",
            "host": verify_mode,
            "local": {"claimName": f"{verify_mode}-backup-repository"},
            "passwordSecret": {
                "name": f"{verify_mode}-backup-password",
                "key": "password",
            },
        },
        "source": {
            "mode": source_mode,
            "claimName": f"{verify_mode}-data",
            "readOnly": True,
            "targetPodLabels": {"app.kubernetes.io/name": verify_mode},
            "victoria": victoria_cfg,
        },
        "restoreTest": {
            "scratch": {
                "type": "ephemeralPvc",
                "storageClassName": "longhorn-single-node-delete",
                "size": "22Gi",
            },
            "verify": {"mode": verify_mode},
        },
        "retention": {"tags": [verify_mode]},
        "networkPolicy": {
            "enabled": True,
            "ambient": True,
            "victoriaPort": port,
        },
    }


class ResticBackupChartContractTest(unittest.TestCase):
    def test_helm_lint_strict_and_rendered_script_syntax(self) -> None:
        shellcheck = shutil.which("shellcheck")
        direct_creds = direct_values()
        direct_creds["repository"]["credentials"] = {
            "enabled": True,
            "kvPath": "sample-app/restic-password",
            "provisioner": {"enabled": True},
        }
        direct_creds["repository"]["autoInit"] = {"enabled": True}

        for label, values in (
            ("direct-files", direct_values()),
            ("direct-credentials", direct_creds),
            ("victoria-metrics", victoria_values("victoria-metrics")),
            ("victoria-logs", victoria_values("victoria-logs")),
        ):
            with self.subTest(profile=label):
                lint = subprocess.run(
                    ["helm", "lint", "--strict", str(CHART), "-f", "-"],
                    input=yaml.safe_dump(values),
                    text=True,
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
                scripts = scripts_from_docs(render_docs(values))
                with tempfile.TemporaryDirectory(prefix="restic-sh-") as tmp:
                    for filename, content in scripts.items():
                        if not filename.endswith(".sh"):
                            continue
                        script_path = Path(tmp) / filename
                        script_path.write_text(content, encoding="utf-8")
                        syntax = subprocess.run(
                            ["sh", "-n", str(script_path)],
                            text=True,
                            capture_output=True,
                            timeout=10,
                            check=False,
                        )
                        self.assertEqual(syntax.returncode, 0, syntax.stderr)
                        if shellcheck is not None:
                            sc = subprocess.run(
                                [shellcheck, "-s", "sh", str(script_path)],
                                text=True,
                                capture_output=True,
                                timeout=10,
                                check=False,
                            )
                            self.assertEqual(sc.returncode, 0, sc.stdout + sc.stderr)

    def test_invalid_values_fail_closed(self) -> None:
        def mutate_direct(fn: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
            cfg = direct_values()
            fn(cfg)
            return cfg

        def mutate_vm(fn: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
            cfg = victoria_values("victoria-metrics")
            fn(cfg)
            return cfg

        cases: list[tuple[str, dict[str, Any], str]] = [
            (
                "unpinned restic image",
                mutate_direct(
                    lambda c: c.update({"images": {"restic": "restic:0.20"}})
                ),
                "sha256",
            ),
            (
                "unpinned victoriaMetrics image",
                mutate_vm(
                    lambda c: c.update(
                        {
                            "images": {
                                "restic": RESTIC_PIN,
                                "victoriaMetrics": "victoria-metrics:latest",
                            }
                        }
                    )
                ),
                "sha256",
            ),
            (
                "unpinned alpine image",
                mutate_vm(
                    lambda c: c.update(
                        {
                            "images": {
                                "restic": RESTIC_PIN,
                                "alpine": "alpine:3.23",
                            }
                        }
                    )
                ),
                "sha256",
            ),
            (
                "victoria-snapshot without targetPodLabels",
                mutate_vm(lambda c: c["source"].update({"targetPodLabels": {}})),
                "targetPodLabels",
            ),
            (
                "retired prometheus-tsdb source mode",
                mutate_direct(
                    lambda c: c["source"].update({"mode": "prometheus-tsdb"})
                ),
                "source.mode",
            ),
            (
                "retired prometheus-tsdb verify mode",
                mutate_direct(
                    lambda c: c["restoreTest"]["verify"].update(
                        {"mode": "prometheus-tsdb"}
                    )
                ),
                "restoreTest.verify.mode",
            ),
            (
                "unsupported repository type",
                mutate_direct(lambda c: c["repository"].update({"type": "s3"})),
                "unsupported",
            ),
            (
                "direct with readOnly=false",
                mutate_direct(lambda c: c["source"].update({"readOnly": False})),
                "readOnly",
            ),
            (
                "empty retention tags",
                mutate_direct(lambda c: c["retention"].update({"tags": []})),
                "retention.tags",
            ),
            (
                "pendingTag inside retention tags",
                mutate_direct(
                    lambda c: c["retention"].update(
                        {"tags": ["sample-app", "restic-backup-pending"]}
                    )
                ),
                "pendingTag",
            ),
            (
                "prune enabled without positive keep",
                mutate_direct(
                    lambda c: c["retention"].update(
                        {"pruneEnabled": True, "keepDaily": 0, "keepWeekly": 0}
                    )
                ),
                "keepDaily",
            ),
            (
                "files verify traversal path",
                mutate_direct(
                    lambda c: c["restoreTest"]["verify"]["files"].update(
                        {"required": ["../escape"]}
                    )
                ),
                "relative path",
            ),
            (
                "custom verify without pinned image",
                mutate_direct(
                    lambda c: c["restoreTest"]["verify"].update(
                        {
                            "mode": "custom",
                            "custom": {"image": "alpine:3", "command": ["true"]},
                        }
                    )
                ),
                "sha256",
            ),
            (
                "credentials kvPath with kv/ prefix",
                mutate_direct(
                    lambda c: c["repository"].update(
                        {
                            "credentials": {
                                "enabled": True,
                                "kvPath": "kv/sample-app/restic-password",
                            }
                        }
                    )
                ),
                "clean relative KV path",
            ),
            (
                "credentials kvPath with traversal",
                mutate_direct(
                    lambda c: c["repository"].update(
                        {
                            "credentials": {
                                "enabled": True,
                                "kvPath": "sample-app/../secret",
                            }
                        }
                    )
                ),
                "clean relative KV path",
            ),
            (
                "credentials invalid deletionPolicy",
                mutate_direct(
                    lambda c: c["repository"].update(
                        {
                            "credentials": {
                                "enabled": True,
                                "kvPath": "sample-app/restic-password",
                                "deletionPolicy": "Destroy",
                            }
                        }
                    )
                ),
                "deletionPolicy",
            ),
            (
                "provisioner unpinned image",
                mutate_direct(
                    lambda c: c["repository"].update(
                        {
                            "credentials": {
                                "enabled": True,
                                "kvPath": "sample-app/restic-password",
                                "provisioner": {
                                    "enabled": True,
                                    "image": "python:3.15-slim",
                                },
                            }
                        }
                    )
                ),
                "sha256",
            ),
        ]
        for case_name, values, expected_error in cases:
            with self.subTest(case=case_name):
                res = render_chart(values)
                self.assertNotEqual(res.returncode, 0, f"{case_name} should fail")
                self.assertIn(expected_error, res.stderr)

    def test_victoria_render_security_placement_and_isolation(self) -> None:
        tools_lock = json.loads(CI_DEPS.read_text(encoding="utf-8"))["tools"]
        for mode in ("victoria-metrics", "victoria-logs"):
            with self.subTest(mode=mode):
                docs = render_docs(victoria_values(mode))
                by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}
                cron = by_key["CronJob", f"{mode}-backup"]
                self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
                self.assertEqual(cron["spec"]["timeZone"], "Europe/Berlin")

                pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
                self.assertEqual(pod["restartPolicy"], "Never")
                self.assertIs(pod["automountServiceAccountToken"], False)
                self.assertIs(pod["enableServiceLinks"], False)
                terms = pod["affinity"]["podAffinity"][
                    "requiredDuringSchedulingIgnoredDuringExecution"
                ]
                self.assertEqual(
                    terms,
                    [
                        {
                            "labelSelector": {
                                "matchLabels": {"app.kubernetes.io/name": mode}
                            },
                            "topologyKey": "kubernetes.io/hostname",
                        }
                    ],
                )

                init_containers = pod["initContainers"]
                main_containers = pod["containers"]
                self.assertEqual(
                    [c["name"] for c in init_containers],
                    ["backup-and-restore", "verify-server", "verify"],
                )
                self.assertEqual(
                    [c["name"] for c in main_containers], ["promote-and-prune"]
                )
                self.assertEqual(
                    init_containers[0]["image"].split("@")[0],
                    f"docker.io/restic/restic:{tools_lock['restic']['version']}",
                )
                for container in init_containers + main_containers:
                    self.assertRegex(container["image"], r"@sha256:[0-9a-f]{64}$")
                    self.assertNotIn("envFrom", container)
                    sc = container["securityContext"]
                    self.assertIs(sc["readOnlyRootFilesystem"], True)
                    self.assertIs(sc["allowPrivilegeEscalation"], False)
                    self.assertEqual(sc["capabilities"]["drop"], ["ALL"])

                # Stage-2 verifiers have zero secret/repository/source access.
                for verifier in init_containers[1:]:
                    for env_entry in verifier.get("env", []):
                        value_from = env_entry.get("valueFrom", {})
                        self.assertNotIn("secretKeyRef", value_from)
                        self.assertNotIn("configMapKeyRef", value_from)
                    self.assertTrue(
                        {m["name"] for m in verifier["volumeMounts"]}.issubset(
                            {"scratch", "scripts"}
                        )
                    )

                promote_env = {
                    e["name"]: e.get("value") for e in main_containers[0]["env"]
                }
                self.assertEqual(promote_env["GOGC"], "20")

    def test_credentials_and_provisioner_rendering_and_execution(self) -> None:
        # 1. Opt-in disabled by default: no OpenBao/VSO/provisioner objects rendered.
        default_docs = render_docs(direct_values())
        self.assertFalse(
            any(
                d["kind"]
                in (
                    "VaultStaticSecret",
                    "VaultAuth",
                    "Policy",
                    "AuthBackendRole",
                )
                or (
                    d["kind"] == "Job"
                    and d["metadata"]["name"].endswith("-password-provisioner")
                )
                for d in default_docs
            )
        )

        # 2. Dedicated VSO identity + create-once password provisioner enabled.
        cfg = direct_values()
        cfg["repository"]["credentials"] = {
            "enabled": True,
            "kvPath": "sample-app/restic-password",
            "provisioner": {"enabled": True},
        }
        docs = render_docs(cfg)
        by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}

        vso_sa = by_key["ServiceAccount", "sample-direct-backup-vso"]
        self.assertIs(vso_sa["automountServiceAccountToken"], False)
        vso_auth = by_key["VaultAuth", "sample-direct-backup-vso"]
        self.assertEqual(
            vso_auth["spec"],
            {
                "vaultConnectionRef": "vault-secrets-operator/default",
                "method": "kubernetes",
                "mount": "kubernetes",
                "kubernetes": {
                    "role": "sample-direct-backup-vso",
                    "serviceAccount": "sample-direct-backup-vso",
                    "tokenExpirationSeconds": 600,
                },
            },
        )
        vso_policy = by_key["Policy", "sample-direct-backup-vso-read"]
        self.assertEqual(vso_policy["spec"]["deletionPolicy"], "Delete")
        self.assertIn(
            'path "kv/data/sample-app/restic-password" { capabilities = ["read"] }',
            vso_policy["spec"]["forProvider"]["policy"],
        )
        vso_role = by_key["AuthBackendRole", "sample-direct-backup-vso"]
        self.assertEqual(
            vso_role["spec"]["forProvider"]["tokenPolicies"],
            ["sample-direct-backup-vso-read"],
        )

        vss = by_key["VaultStaticSecret", "sample-repo-secret"]
        self.assertEqual(vss["spec"]["vaultAuthRef"], "sample-direct-backup-vso")
        self.assertEqual(vss["spec"]["path"], "sample-app/restic-password")
        self.assertEqual(
            vss["spec"]["destination"]["transformation"]["templates"]["password"][
                "text"
            ],
            '{{- template "requiredValue" '
            '(dict "key" "password" "value" (get .Secrets "password")) -}}',
        )

        prov_name = "sample-direct-backup-password-provisioner"
        prov_policy = by_key["Policy", prov_name]["spec"]["forProvider"]["policy"]
        self.assertIn(
            'path "kv/data/sample-app/restic-password" '
            '{ capabilities = ["read", "create"] }',
            prov_policy,
        )
        self.assertNotIn('"update"', prov_policy)
        self.assertNotIn('"delete"', prov_policy)

        prov_role = by_key["AuthBackendRole", prov_name]["spec"]["forProvider"]
        self.assertEqual(prov_role["audience"], f"vault://{prov_name}")
        self.assertEqual(prov_role["tokenPolicies"], [prov_name])

        openbao_ingress = by_key["NetworkPolicy", f"allow-{prov_name}"]
        self.assertEqual(openbao_ingress["metadata"]["namespace"], "openbao")
        self.assertEqual(openbao_ingress["spec"]["policyTypes"], ["Ingress"])
        self.assertEqual(
            openbao_ingress["spec"]["ingress"][0]["from"],
            [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "sample-app"}
                    },
                    "podSelector": {
                        "matchLabels": {"app.kubernetes.io/name": prov_name}
                    },
                }
            ],
        )

        prov_job = by_key["Job", prov_name]
        self.assertEqual(
            prov_job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "Sync"
        )
        self.assertEqual(
            prov_job["metadata"]["annotations"][
                "argocd.argoproj.io/hook-delete-policy"
            ],
            "BeforeHookCreation,HookSucceeded",
        )
        prov_pod = prov_job["spec"]["template"]["spec"]
        self.assertEqual(prov_pod["serviceAccountName"], prov_name)
        self.assertIs(prov_pod["automountServiceAccountToken"], False)
        self.assertIs(prov_pod["enableServiceLinks"], False)
        self.assertIn(
            {"name": "helper", "configMap": {"name": "openbao-secrets-helper"}},
            prov_pod["volumes"],
        )
        prov_cm = by_key["ConfigMap", prov_name]
        script = str(prov_cm["data"]["provision.py"])

        # Execute the rendered provision.py in-process against the real
        # charts/openbao-secrets-helper/files/openbao_secrets_helper.py.
        import contextlib
        import io
        import types
        from unittest.mock import patch

        helper = types.ModuleType("openbao_secrets_helper")
        helper_src = (
            INFRA / "charts/openbao-secrets-helper/files/openbao_secrets_helper.py"
        ).read_text(encoding="utf-8")
        exec(compile(helper_src, "openbao_secrets_helper.py", "exec"), helper.__dict__)

        kv_store: dict[str, dict[str, Any]] = {}
        write_calls: list[dict[str, Any]] = []

        def fake_request(
            _base: str,
            path: str,
            _token: str,
            data: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if data is not None:
                self.assertEqual(path, "kv/data/sample-app/restic-password")
                write_calls.append(data)
                if (
                    data.get("options") != {"cas": 0}
                    or "sample-app/restic-password" in kv_store
                ):
                    raise vars(helper)["APIError"](400)
                kv_store["sample-app/restic-password"] = dict(data["data"])
                return {}
            if path == "kv/data/sample-app/restic-password":
                if "sample-app/restic-password" not in kv_store:
                    raise vars(helper)["APIError"](404)
                return {"data": {"data": dict(kv_store["sample-app/restic-password"])}}
            if path == "kv/metadata/sample-app/restic-password":
                if "sample-app/restic-password" not in kv_store:
                    raise vars(helper)["APIError"](404)
                return {"data": {"versions": {"1": {}}}}
            raise vars(helper)["APIError"](404)

        namespace: dict[str, Any] = {"__name__": "fixture"}
        with (
            patch.dict("sys.modules", {"openbao_secrets_helper": helper}),
            patch.object(helper, "request", new=fake_request),
            patch.object(helper, "login", return_value="tok-123") as mock_login,
            contextlib.redirect_stdout(io.StringIO()) as stdout_buf,
        ):
            exec(compile(script, "provision.py", "exec"), namespace)
            main_fn = namespace["main"]
            assert callable(main_fn)
            # Run 1: creates secret with CAS=0 and service-credentials-v1 ownership.
            main_fn()
            self.assertIn(
                "Credential verified: sample-app/restic-password",
                stdout_buf.getvalue(),
            )
            mock_login.assert_called_with(prov_name)
            self.assertEqual(len(write_calls), 1)
            self.assertEqual(write_calls[0]["options"], {"cas": 0})
            first_pw = kv_store["sample-app/restic-password"]["password"]
            self.assertTrue(first_pw)
            self.assertEqual(
                kv_store["sample-app/restic-password"]["managed-by"],
                "service-credentials-v1",
            )

            # Run 2: idempotent verify — never overwrites or issues a second write.
            main_fn()
            self.assertEqual(len(write_calls), 1)
            self.assertEqual(
                kv_store["sample-app/restic-password"]["password"], first_pw
            )

            # Run 3: foreign secret without managed-by marker fails closed.
            kv_store["sample-app/restic-password"] = {"password": "manual-only"}
            with self.assertRaisesRegex(
                vars(helper)["Failure"], "foreign or malformed ownership"
            ):
                main_fn()
            self.assertEqual(len(write_calls), 1)

    def test_victoria_metrics_verify_lookback(self) -> None:
        cfg: dict[str, Any] = {
            "name": "victoria-metrics-backup",
            "namespace": "victoria-metrics",
            "schedule": "20 3 * * *",
            "repository": {
                "type": "local",
                "host": "victoria-metrics",
                "local": {"claimName": "victoria-metrics-backup-repository"},
                "passwordSecret": {
                    "name": "victoria-metrics-backup-password",
                    "key": "password",
                },
            },
            "source": {
                "mode": "victoria-snapshot",
                "claimName": "victoria-metrics-data",
                "readOnly": True,
                "targetPodLabels": {"app.kubernetes.io/name": "victoria-metrics"},
                "victoria": {
                    "apiUrl": "http://victoria-metrics.victoria-metrics.svc:8428",
                },
            },
            "restoreTest": {
                "scratch": {
                    "type": "ephemeralPvc",
                    "storageClassName": "longhorn-single-node-delete",
                    "size": "22Gi",
                },
                "verify": {"mode": "victoria-metrics"},
            },
            "retention": {"tags": ["victoria-metrics"]},
            "networkPolicy": {
                "enabled": True,
                "ambient": True,
                "victoriaPort": 8428,
            },
        }
        docs = render_docs(cfg)
        cronjob = next(d for d in docs if d["kind"] == "CronJob")
        init_containers = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"][
            "initContainers"
        ]
        verify_container = next(c for c in init_containers if c["name"] == "verify")
        verify_env = {
            e["name"]: e["value"] for e in verify_container["env"] if "value" in e
        }
        self.assertEqual(verify_env["VERIFY_LOOKBACK"], "2h")

        # Invalid lookback duration fails closed at render time.
        bad_cfg = yaml.safe_load(yaml.safe_dump(cfg))
        bad_cfg["restoreTest"]["verify"]["victoriaMetrics"] = {"lookback": "2h&foo=1"}
        proc = subprocess.run(
            ["helm", "template", "test-release", str(CHART), "-f", "-"],
            input=yaml.safe_dump(bad_cfg),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("lookback", proc.stderr)

        # verify-victoria.sh sends step=<VERIFY_LOOKBACK> to /api/v1/query.
        received_posts: list[tuple[str, str]] = []

        class MockVictoriaHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/health":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"OK")
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                received_posts.append((self.path, body))
                self.send_response(200)
                self.end_headers()
                if "step=2h" in body:
                    self.wfile.write(
                        b'{"status":"success","data":{"result":[{"metric":{}}]}}'
                    )
                else:
                    self.wfile.write(b'{"status":"success","data":{"result":[]}}')

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockVictoriaHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]

        scripts = scripts_from_docs(docs)
        with tempfile.TemporaryDirectory(prefix="verify-vm-") as tmp:
            script = Path(tmp) / "verify-victoria.sh"
            script.write_text(scripts["verify-victoria.sh"], encoding="utf-8")
            result = subprocess.run(
                ["sh", str(script)],
                env={
                    **os.environ,
                    "POD_NAME": "vm-backup-test-1",
                    "VERIFY_MODE": "victoria-metrics",
                    "VERIFY_URL": f"http://127.0.0.1:{port}",
                    "VERIFY_QUERY": "up",
                    "VERIFY_LOOKBACK": "2h",
                    "READY_TIMEOUT_SECONDS": "5",
                    "QUERY_TIMEOUT_SECONDS": "5",
                },
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(
                "stage=verify-victoria mode=victoria-metrics result=PASS",
                result.stdout,
            )
            self.assertEqual(received_posts, [("/api/v1/query", "query=up&step=2h")])

            # Invalid lookback in env fails closed before querying.
            bad_env = subprocess.run(
                ["sh", str(script)],
                env={
                    **os.environ,
                    "POD_NAME": "vm-backup-test-2",
                    "VERIFY_MODE": "victoria-metrics",
                    "VERIFY_URL": f"http://127.0.0.1:{port}",
                    "VERIFY_QUERY": "up",
                    "VERIFY_LOOKBACK": "2h&bad=1",
                },
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertNotEqual(bad_env.returncode, 0)
            self.assertIn("failed_step=validate-inputs", bad_env.stderr)


class ResticBackupBehaviorTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="restic-behavior-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.scripts_dir = self.root / "scripts"
        self.scripts_dir.mkdir()
        self.password = "disposable-ci-password-only"
        self.restic = pinned_tool(self, "restic")

    def run_restic(
        self, *args: str, data: bytes | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        env = {
            **os.environ,
            "RESTIC_REPOSITORY": f"local:{self.repo}",
            "RESTIC_PASSWORD": self.password,
        }
        return subprocess.run(
            [self.restic, "--no-cache", *args],
            input=data,
            env=env,
            capture_output=True,
            timeout=60,
            check=True,
        )

    def write_rendered_scripts(self, values: dict[str, Any]) -> dict[str, Path]:
        written: dict[str, Path] = {}
        for name, body in scripts_from_docs(render_docs(values)).items():
            path = self.scripts_dir / name
            path.write_text(body, encoding="utf-8")
            written[name] = path
        return written

    def snapshots_json(self) -> list[dict[str, Any]]:
        out = self.run_restic("snapshots", "--json").stdout
        parsed = json.loads(out.decode("utf-8"))
        assert isinstance(parsed, list)
        return parsed

    def test_exact_id_handoff_locks_and_fail_closed_gates(self) -> None:
        scripts = self.write_rendered_scripts(direct_values())
        source = self.root / "source"
        (source / "nested").mkdir(parents=True)
        (source / "state.json").write_text('{"ok": true}\n', encoding="utf-8")
        (source / "nested/config.txt").write_text("expected-v1\n", encoding="utf-8")

        base_env = {
            **os.environ,
            "RESTIC_BIN": self.restic,
            "RESTIC_REPOSITORY": str(self.repo),
            "RESTIC_PASSWORD": self.password,
            "BACKUP_HOST": "sample-app",
            "SOURCE_MODE": "direct",
            "SOURCE_PATH": str(source),
            "VERIFY_MODE": "files",
            "REQUIRED_FILES_PATH": str(scripts["required-files.txt"]),
            "PENDING_TAG": "restic-backup-pending",
            "PROMOTE_TAGS": "sample-app",
            "SCRATCH_DIR": str(self.scratch),
            "PRUNE_ENABLED": "false",
            "POD_NAME": "sample-direct-backup-attempt-1",
        }

        # 1. Uninitialized repo fails closed and never runs `restic init`.
        uninit = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env=base_env,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(uninit.returncode, 0)
        self.assertIn("failed_stage=preflight", uninit.stderr)
        self.assertIn("pod=sample-direct-backup-attempt-1", uninit.stderr)
        self.assertFalse((self.repo / "config").exists())

        # Initialize real repo; wrong password must also fail closed.
        self.run_restic("init")
        bad_pw = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env={**base_env, "RESTIC_PASSWORD": "wrong-password"},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(bad_pw.returncode, 0)
        self.assertIn("failed_stage=preflight", bad_pw.stderr)

        # 2. Active lock from another live writer must fail closed before capture;
        #    killing the writer (dead local PID) makes the lock stale so `unlock`
        #    clears it on the next run.
        holder = subprocess.Popen(
            [
                self.restic,
                "--repo",
                f"local:{self.repo}",
                "--no-cache",
                "backup",
                "--stdin",
                "--stdin-filename",
                "/hold",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "RESTIC_PASSWORD": self.password},
        )
        try:
            locks_dir = self.repo / "locks"
            deadline = time.time() + 10
            while time.time() < deadline and not list(locks_dir.iterdir()):
                time.sleep(0.05)
            self.assertTrue(list(locks_dir.iterdir()), "holder did not create lock")
            active_lock_res = subprocess.run(
                ["sh", str(scripts["backup-and-restore.sh"])],
                env=base_env,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertNotEqual(active_lock_res.returncode, 0)
            self.assertIn("error=active-lock-present", active_lock_res.stderr)
            self.assertEqual(self.snapshots_json(), [])
        finally:
            holder.send_signal(signal.SIGKILL)
            holder.wait(timeout=10)
            if holder.stdin is not None:
                holder.stdin.close()

        # After SIGKILL, the lock file remains on disk as a stale dead-PID lock.
        self.assertTrue(list((self.repo / "locks").iterdir()))

        # 3. Stale exclusive lock semantics: unlock MUST run before cat config
        #    (and never pass --remove-all) so a stale exclusive lock cannot deadlock.
        excl_marker = self.root / "stale-exclusive-lock"
        excl_marker.write_text("stale", encoding="utf-8")
        excl_shim = self.root / "restic-stale-exclusive"
        excl_shim.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "$3" = unlock ]; then\n'
            '  for arg in "$@"; do\n'
            '    if [ "$arg" = "--remove-all" ]; then exit 99; fi\n'
            "  done\n"
            f'  rm -f "{excl_marker}"\n'
            "fi\n"
            f'if [ "$3" = cat ] && [ -e "{excl_marker}" ]; then\n'
            '  echo "repository is already locked exclusively" >&2\n'
            "  exit 1\n"
            "fi\n"
            f'exec "{self.restic}" "$@"\n',
            encoding="utf-8",
        )
        excl_shim.chmod(0o700)
        excl_res = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env={**base_env, "RESTIC_BIN": str(excl_shim)},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(excl_res.returncode, 0, excl_res.stdout + excl_res.stderr)
        self.assertFalse(excl_marker.exists())
        self.assertEqual(list((self.repo / "locks").iterdir()), [])

        # 4. Partial nonzero backup (exit 3), missing/invalid snapshot_id, and
        #    forced restore failure must all fail closed with no handoff file.
        for label, shim_body, expected_stderr in (
            (
                "partial exit 3",
                'if [ "$3" = backup ]; then exit 3; fi\n',
                "failed_stage=backup",
            ),
            (
                "missing snapshot_id",
                'if [ "$3" = backup ]; then printf \'{"message_type":"summary"}\\n\'; exit 0; fi\n',
                "error=missing-or-invalid-snapshot-id",
            ),
            (
                "invalid snapshot_id",
                'if [ "$3" = backup ]; then printf \'{"message_type":"summary","snapshot_id":"not-hex"}\\n\'; exit 0; fi\n',
                "error=missing-or-invalid-snapshot-id",
            ),
            (
                "forced restore failure",
                'if [ "$3" = restore ]; then echo "corrupt pack" >&2; exit 1; fi\n',
                "failed_stage=restore",
            ),
        ):
            with self.subTest(failure=label):
                shim = self.root / f"shim-{label.replace(' ', '-')}"
                shim.write_text(
                    f'#!/bin/sh\n{shim_body}exec "{self.restic}" "$@"\n',
                    encoding="utf-8",
                )
                shim.chmod(0o700)
                res = subprocess.run(
                    ["sh", str(scripts["backup-and-restore.sh"])],
                    env={**base_env, "RESTIC_BIN": str(shim)},
                    text=True,
                    capture_output=True,
                    timeout=60,
                    check=False,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected_stderr, res.stderr)
                self.assertFalse((self.scratch / "snapshot-id").exists())

        # 5. Exact-ID handoff: inject a newer corrupt snapshot right after backup;
        #    restore MUST restore the attempt's exact ID, never `latest`.
        poison_dir = self.root / "poison"
        (poison_dir / "nested").mkdir(parents=True)
        (poison_dir / "state.json").write_text('{"corrupt": true}\n', encoding="utf-8")
        (poison_dir / "nested/config.txt").write_text("POISON\n", encoding="utf-8")
        race_shim = self.root / "restic-race"
        race_shim.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            f'"{self.restic}" "$@"\n'
            'if [ "$3" = backup ]; then\n'
            f'  "{self.restic}" --repo "local:$RESTIC_REPOSITORY" --no-cache '
            f'backup --host sample-app --tag restic-backup-pending "{poison_dir}" '
            ">/dev/null 2>&1\n"
            "fi\n",
            encoding="utf-8",
        )
        race_shim.chmod(0o700)
        stage1 = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env={**base_env, "RESTIC_BIN": str(race_shim)},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(stage1.returncode, 0, stage1.stdout + stage1.stderr)
        verified_id = (self.scratch / "snapshot-id").read_text(encoding="utf-8").strip()
        self.assertRegex(verified_id, r"^[0-9a-f]{64}$")
        restored_root = Path(
            (self.scratch / "restored-root").read_text(encoding="utf-8").strip()
        )
        self.assertEqual(
            (restored_root / "nested/config.txt").read_text(encoding="utf-8"),
            "expected-v1\n",
        )

        # 6. Promote exact verified ID and log both verified & promoted snapshot IDs.
        stage3 = subprocess.run(
            ["sh", str(scripts["promote-and-prune.sh"])],
            env=base_env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(stage3.returncode, 0, stage3.stdout + stage3.stderr)
        self.assertIn(f"verified_snapshot_id={verified_id}", stage3.stdout)
        snaps = self.snapshots_json()
        promoted = [s for s in snaps if s.get("original") == verified_id]
        self.assertEqual(len(promoted), 1)
        promoted_id = promoted[0]["id"]
        self.assertNotEqual(promoted_id, verified_id)
        self.assertEqual(promoted[0].get("tags"), ["sample-app"])
        self.assertIn(f"promoted_snapshot_id={promoted_id}", stage3.stdout)

        # 7. Missing required file fails closed with no handoff file or promotion.
        (source / "nested/config.txt").unlink()
        missing_res = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env=base_env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(missing_res.returncode, 0)
        self.assertIn("failed_stage=verify-files", missing_res.stderr)
        self.assertFalse((self.scratch / "snapshot-id").exists())

        # 8. Post-tag lookup failure reports tag_applied=true distinctly.
        (source / "nested/config.txt").write_text("expected-v2\n", encoding="utf-8")
        stage1_v2 = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env=base_env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(stage1_v2.returncode, 0, stage1_v2.stdout + stage1_v2.stderr)
        lookup_fail_shim = self.root / "restic-lookup-fail"
        lookup_fail_shim.write_text(
            "#!/bin/sh\n"
            'if [ "$3" = snapshots ] && [ "$5" = --host ]; then printf "[]\\n"; exit 0; fi\n'
            f'exec "{self.restic}" "$@"\n',
            encoding="utf-8",
        )
        lookup_fail_shim.chmod(0o700)
        lookup_fail = subprocess.run(
            ["sh", str(scripts["promote-and-prune.sh"])],
            env={**base_env, "RESTIC_BIN": str(lookup_fail_shim)},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(lookup_fail.returncode, 0)
        self.assertIn("stage=promote-resolve-id", lookup_fail.stderr)
        self.assertIn("tag_applied=true", lookup_fail.stderr)

        # 9. Post-promotion check failure reports promoted=true distinctly.
        stage1_v3 = subprocess.run(
            ["sh", str(scripts["backup-and-restore.sh"])],
            env=base_env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(stage1_v3.returncode, 0, stage1_v3.stdout + stage1_v3.stderr)
        check_fail_shim = self.root / "restic-check-fail"
        check_fail_shim.write_text(
            "#!/bin/sh\n"
            'if [ "$3" = check ]; then echo "simulated check error" >&2; exit 1; fi\n'
            f'exec "{self.restic}" "$@"\n',
            encoding="utf-8",
        )
        check_fail_shim.chmod(0o700)
        post_fail = subprocess.run(
            ["sh", str(scripts["promote-and-prune.sh"])],
            env={**base_env, "RESTIC_BIN": str(check_fail_shim)},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertNotEqual(post_fail.returncode, 0)
        self.assertIn("stage=post-promotion-maintenance", post_fail.stderr)
        self.assertIn("failed_stage=check", post_fail.stderr)
        self.assertIn("promoted=true", post_fail.stderr)

    def test_mixed_retention_legacy_tar_and_directory_snapshots(self) -> None:
        self.run_restic("init")
        scripts = self.write_rendered_scripts(direct_values())
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

        # Seed 4 legacy K8up Tar-stream snapshots across distinct days (days -10..-7).
        for day_offset in (10, 9, 8, 7):
            snap_time = (now - dt.timedelta(days=day_offset)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            self.run_restic(
                "backup",
                "--stdin",
                "--stdin-filename",
                "/kube-prometheus-stack-snapshottar",
                "--host",
                "kube-prometheus-stack",
                "--tag",
                "prometheus-tsdb,prometheus-replica-0",
                "--time",
                snap_time,
                data=f"legacy-tar-{day_offset}".encode("utf-8"),
            )

        # Seed 2 promoted directory snapshots on different snapshot paths (days -4, -3).
        for day_offset in (4, 3):
            snap_dir = self.root / f"dir-snap-{day_offset}"
            snap_dir.mkdir()
            (snap_dir / "payload").write_text(f"dir-{day_offset}", encoding="utf-8")
            snap_time = (now - dt.timedelta(days=day_offset)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            self.run_restic(
                "backup",
                "--host",
                "kube-prometheus-stack",
                "--tag",
                "prometheus-tsdb,prometheus-replica-0",
                "--time",
                snap_time,
                str(snap_dir),
            )

        # Seed 1 unpromoted pending snapshot (day -1); must not consume a slot.
        pending_dir = self.root / "pending-snap"
        pending_dir.mkdir()
        (pending_dir / "payload").write_text("unverified", encoding="utf-8")
        self.run_restic(
            "backup",
            "--host",
            "kube-prometheus-stack",
            "--tag",
            "restic-backup-pending",
            "--time",
            (now - dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
            str(pending_dir),
        )

        # Seed 1 unrelated workload snapshot — must remain completely untouched.
        other_dir = self.root / "other-workload"
        other_dir.mkdir()
        (other_dir / "payload").write_text("unrelated", encoding="utf-8")
        self.run_restic(
            "backup",
            "--host",
            "other-workload",
            "--tag",
            "other",
            "--time",
            (now - dt.timedelta(days=20)).strftime("%Y-%m-%d %H:%M:%S"),
            str(other_dir),
        )

        # Seed the fresh verified pending snapshot (today) and hand off its exact ID.
        fresh_dir = self.root / "fresh-dir-snap"
        fresh_dir.mkdir()
        (fresh_dir / "payload").write_text("today", encoding="utf-8")
        out = self.run_restic(
            "backup",
            "--json",
            "--host",
            "kube-prometheus-stack",
            "--tag",
            "restic-backup-pending",
            str(fresh_dir),
        ).stdout.decode("utf-8")
        fresh_id = next(
            json.loads(line)["snapshot_id"]
            for line in out.splitlines()
            if json.loads(line).get("message_type") == "summary"
        )
        (self.scratch / "snapshot-id").write_text(fresh_id + "\n", encoding="utf-8")

        # Run rendered promote-and-prune.sh with keepDaily=4, keepWeekly=0:
        # 4 legacy Tar + 2 older dir + 1 newly promoted dir = 7 eligible ->
        # keep 4 (3 dir + 1 newest legacy Tar) and prune 3 oldest Tar snapshots.
        res = subprocess.run(
            ["sh", str(scripts["promote-and-prune.sh"])],
            env={
                **os.environ,
                "RESTIC_BIN": self.restic,
                "RESTIC_REPOSITORY": str(self.repo),
                "RESTIC_PASSWORD": self.password,
                "BACKUP_HOST": "kube-prometheus-stack",
                "PENDING_TAG": "restic-backup-pending",
                "PROMOTE_TAGS": "prometheus-tsdb,prometheus-replica-0",
                "SCRATCH_DIR": str(self.scratch),
                "PRUNE_ENABLED": "true",
                "KEEP_DAILY": "4",
                "KEEP_WEEKLY": "0",
                "KEEP_MONTHLY": "0",
                "KEEP_LAST": "0",
            },
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        snaps = self.snapshots_json()
        eligible = [
            s
            for s in snaps
            if s.get("hostname") == "kube-prometheus-stack"
            and set(s.get("tags", [])) == {"prometheus-tsdb", "prometheus-replica-0"}
        ]
        self.assertEqual(len(eligible), 4)
        tar_kept = [
            s for s in eligible if s["paths"] == ["/kube-prometheus-stack-snapshottar"]
        ]
        dir_kept = [
            s for s in eligible if s["paths"] != ["/kube-prometheus-stack-snapshottar"]
        ]
        self.assertEqual(len(tar_kept), 1)
        self.assertEqual(len(dir_kept), 3)

        pending_kept = [s for s in snaps if s.get("tags") == ["restic-backup-pending"]]
        self.assertEqual(len(pending_kept), 1)
        unrelated_kept = [s for s in snaps if s.get("hostname") == "other-workload"]
        self.assertEqual(len(unrelated_kept), 1)
        self.run_restic("check")

    def test_auto_init_hook_rendering_and_fail_closed_guards(self) -> None:
        # Enabled by default without explicit repository.autoInit override.
        cfg = direct_values()
        docs = render_docs(cfg)
        by_key = {(d["kind"], d["metadata"]["name"]): d for d in docs}

        # Opt-out disables the init Job and its NetworkPolicy.
        disabled_cfg = direct_values()
        disabled_cfg["repository"]["autoInit"] = {"enabled": False}
        disabled_docs = render_docs(disabled_cfg)
        self.assertFalse(
            any(
                d["metadata"]["name"] == "sample-direct-backup-init"
                for d in disabled_docs
            )
        )

        init_job = by_key["Job", "sample-direct-backup-init"]
        self.assertEqual(
            init_job["metadata"]["annotations"]["argocd.argoproj.io/hook"], "Sync"
        )
        self.assertEqual(
            init_job["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "15"
        )
        init_pod = init_job["spec"]["template"]["spec"]
        self.assertIs(init_pod["automountServiceAccountToken"], False)
        self.assertIs(init_pod["enableServiceLinks"], False)
        self.assertEqual(
            init_job["spec"]["template"]["metadata"]["labels"][
                "istio.io/dataplane-mode"
            ],
            "none",
        )
        init_netpol = by_key["NetworkPolicy", "sample-direct-backup-init"]
        self.assertEqual(init_netpol["spec"]["ingress"], [])
        self.assertEqual(init_netpol["spec"]["egress"], [])

        scripts = self.write_rendered_scripts(cfg)
        init_script = scripts["init-repository.sh"]
        base_env = {
            **os.environ,
            "RESTIC_BIN": self.restic,
            "RESTIC_REPOSITORY": str(self.repo),
            "RESTIC_PASSWORD": self.password,
            "POD_NAME": "sample-direct-backup-init-1",
        }

        # 1. Non-mountpoint fails closed when REQUIRE_MOUNTPOINT=true (default).
        not_mounted = subprocess.run(
            ["sh", str(init_script)],
            env={**base_env, "REQUIRE_MOUNTPOINT": "true"},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(not_mounted.returncode, 0)
        self.assertIn("error=repository-not-a-mountpoint", not_mounted.stderr)
        self.assertFalse((self.repo / "config").exists())

        # 2. Non-empty directory without config (including dotfiles) fails closed.
        stray_dot = self.repo / ".unexpected"
        stray_dot.write_text("stray", encoding="utf-8")
        non_empty = subprocess.run(
            ["sh", str(init_script)],
            env={**base_env, "REQUIRE_MOUNTPOINT": "false"},
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(non_empty.returncode, 0)
        self.assertIn("error=non-empty-uninitialized-repository", non_empty.stderr)
        self.assertFalse((self.repo / "config").exists())
        stray_dot.unlink()

        # 3. Empty directory (with lost+found ignored) initializes cleanly once.
        (self.repo / "lost+found").mkdir()
        first_init = subprocess.run(
            ["sh", str(init_script)],
            env={**base_env, "REQUIRE_MOUNTPOINT": "false"},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            first_init.returncode, 0, first_init.stdout + first_init.stderr
        )
        self.assertIn("stage=init-repo action=init result=PASS", first_init.stdout)
        config_bytes = (self.repo / "config").read_bytes()

        # 4. Re-run on initialized repository verifies without re-initializing.
        second_run = subprocess.run(
            ["sh", str(init_script)],
            env={**base_env, "REQUIRE_MOUNTPOINT": "false"},
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            second_run.returncode, 0, second_run.stdout + second_run.stderr
        )
        self.assertIn("stage=init-repo action=verify result=PASS", second_run.stdout)
        self.assertEqual((self.repo / "config").read_bytes(), config_bytes)

        # 5. Wrong password on existing repository fails closed without re-init.
        wrong_pw = subprocess.run(
            ["sh", str(init_script)],
            env={
                **base_env,
                "REQUIRE_MOUNTPOINT": "false",
                "RESTIC_PASSWORD": "wrong-password",
            },
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(wrong_pw.returncode, 0)
        self.assertIn("error=existing-config-unreadable", wrong_pw.stderr)
        self.assertEqual((self.repo / "config").read_bytes(), config_bytes)


if __name__ == "__main__":
    unittest.main()
