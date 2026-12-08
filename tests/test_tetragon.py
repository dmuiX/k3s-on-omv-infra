"""Offline contracts for Tetragon eBPF runtime security, metrics and policies."""

import json
import unittest

from workload_contracts import Repository


class TetragonContractTest(unittest.TestCase):
    def test_rendered_agent_and_operator_are_bounded_and_hardened(self) -> None:
        repo = Repository()
        docs = repo.render("tetragon")

        (daemonset,) = [d for d in docs if d["kind"] == "DaemonSet"]
        self.assertEqual(daemonset["metadata"]["name"], "tetragon")
        ds_spec = daemonset["spec"]["template"]["spec"]
        self.assertEqual(ds_spec["nodeSelector"], {"compute-class": "standard"})
        self.assertIs(ds_spec["hostNetwork"], True)
        ds_containers = {c["name"]: c for c in ds_spec["containers"]}
        self.assertEqual(
            ds_containers["tetragon"]["resources"],
            {
                "requests": {"cpu": "25m", "memory": "256Mi"},
                "limits": {"memory": "768Mi"},
            },
        )
        self.assertIn(
            {"name": "GOMEMLIMIT", "value": "600MiB"},
            ds_containers["tetragon"]["env"],
        )
        self.assertEqual(
            ds_containers["tetragon"]["startupProbe"]["failureThreshold"], 12
        )
        self.assertEqual(
            ds_containers["export-stdout"]["resources"],
            {
                "requests": {"cpu": "5m", "memory": "32Mi"},
                "limits": {"memory": "128Mi"},
            },
        )
        self.assertEqual(
            ds_containers["export-stdout"]["securityContext"],
            {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
                "seccompProfile": {"type": "RuntimeDefault"},
            },
        )

        (deployment,) = [d for d in docs if d["kind"] == "Deployment"]
        self.assertEqual(deployment["metadata"]["name"], "tetragon-operator")
        self.assertEqual(deployment["spec"]["replicas"], 1)
        op_spec = deployment["spec"]["template"]["spec"]
        self.assertEqual(op_spec["nodeSelector"], {"compute-class": "standard"})
        self.assertEqual(
            op_spec["securityContext"],
            {"seccompProfile": {"type": "RuntimeDefault"}},
        )
        (op_container,) = op_spec["containers"]
        self.assertEqual(
            op_container["securityContext"],
            {
                "runAsUser": 65532,
                "runAsGroup": 65532,
                "runAsNonRoot": True,
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
        )
        self.assertEqual(
            op_container["resources"],
            {
                "requests": {"cpu": "10m", "memory": "64Mi"},
                "limits": {"memory": "192Mi"},
            },
        )

    def test_crds_monitors_network_policy_and_audit_tracing_policies(self) -> None:
        repo = Repository()
        docs = repo.render("tetragon")

        crd_names = {
            d["metadata"]["name"]
            for d in docs
            if d["kind"] == "CustomResourceDefinition"
        }
        self.assertIn("tracingpolicies.cilium.io", crd_names)
        self.assertIn("tracingpoliciesnamespaced.cilium.io", crd_names)

        monitors = {
            d["metadata"]["name"]: d for d in docs if d["kind"] == "ServiceMonitor"
        }
        self.assertEqual(set(monitors), {"tetragon", "tetragon-operator"})

        (netpol,) = [d for d in docs if d["kind"] == "NetworkPolicy"]
        self.assertEqual(
            netpol["metadata"]["name"], "tetragon-operator-metrics-ingress"
        )
        self.assertEqual(
            [p["port"] for p in netpol["spec"]["ingress"][0]["ports"]],
            [2113],
        )

        policies = {
            d["metadata"]["name"]: d for d in docs if d["kind"] == "TracingPolicy"
        }
        self.assertEqual(
            set(policies),
            {
                "audit-sensitive-file-reads",
                "audit-container-shell-and-network-tools",
            },
        )
        for name, policy in policies.items():
            for kprobe in policy["spec"]["kprobes"]:
                for selector in kprobe.get("selectors", []):
                    self.assertEqual(
                        selector.get("matchNamespaces"),
                        [
                            {
                                "namespace": "Mnt",
                                "operator": "NotIn",
                                "values": ["host_ns"],
                            }
                        ],
                        f"{name} must scope to container mount namespaces",
                    )
                    actions = [
                        a.get("action") for a in selector.get("matchActions", [])
                    ]
                    self.assertNotIn(
                        "Sigkill",
                        actions,
                        f"{name} must start in audit-only mode",
                    )

    def test_export_allowlist_and_collector_msg_fields(self) -> None:
        repo = Repository()
        tetragon_docs = repo.render("tetragon")
        (configmap,) = [
            d
            for d in tetragon_docs
            if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "tetragon-config"
        ]
        allowlist = json.loads(configmap["data"]["export-allowlist"])
        self.assertEqual(
            allowlist,
            {
                "event_set": [
                    "PROCESS_KPROBE",
                    "PROCESS_UPROBE",
                    "PROCESS_TRACEPOINT",
                    "PROCESS_LSM",
                ]
            },
        )

        collector_docs = repo.render("victoria-logs-collector")
        (daemonset,) = [
            d
            for d in collector_docs
            if d["kind"] == "DaemonSet"
            and d["metadata"]["name"] == "victoria-logs-collector"
        ]
        (container,) = daemonset["spec"]["template"]["spec"]["containers"]
        self.assertIn(
            "--kubernetesCollector.msgField="
            "message,msg,log,"
            "process_kprobe.policy_name,"
            "process_lsm.policy_name,"
            "process_uprobe.policy_name,"
            "process_tracepoint.policy_name",
            container["args"],
        )
