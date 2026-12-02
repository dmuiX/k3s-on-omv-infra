"""Native Helm defaults, private value files and legacy overlay contracts."""
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from workload_contracts import public_path, render_kustomization

INFRA = Path(__file__).resolve().parents[1]
LIVE = INFRA.parent / 'k3s-on-omv-live'
APPS = INFRA.parent / 'k3s-on-omv-apps'


class InlineHelmValuesTest(unittest.TestCase):
    def test_openbao_automatically_rolls_server_updates(self):
        app = yaml.safe_load((INFRA / '04-openbao/app.yml').read_text())
        source, = [s for s in app['spec']['sources'] if s.get('chart') == 'openbao']
        server = source['helm']['valuesObject']['server']
        self.assertEqual(server['updateStrategyType'], 'RollingUpdate')
        self.assertEqual(server['ha']['replicas'], 3)
        self.assertEqual(server['ha']['disruptionBudget'], {
            'enabled': True, 'maxUnavailable': 1})

    def test_chart_overrides_live_in_the_application(self):
        count = 0
        for repository in (INFRA,):
            for path in repository.glob('**/app.yml'):
                app = yaml.safe_load(path.read_text())
                for source in app['spec'].get('sources', []):
                    if not source.get('chart'):
                        continue
                    helm = source.get('helm', {})
                    for value_file in helm.get('valueFiles', []):
                        self.assertTrue(value_file.startswith('$live/infra/'), str(path))
                        self.assertTrue(value_file.endswith('/values.yml'), str(path))
                    self.assertFalse(helm.get('values'), str(path))
                    if source['chart'] != 'prometheus-operator-crds':
                        self.assertIsInstance(helm.get('valuesObject'), dict, str(path))
                    count += 1
        self.assertGreater(count, 10)

    def test_public_root_and_legacy_overlay_have_one_canonical_public_source(self):
        root = yaml.safe_load((INFRA / 'infra.yml').read_text())
        self.assertEqual(root['spec']['source']['repoURL'], 'https://github.com/dmuiX/k3s-on-omv-infra.git')
        self.assertEqual(root['spec']['source']['path'], '.')
        self.assertEqual(root['spec']['source']['directory'], {
            'recurse': True, 'include': '{*/app.yml,*/*/app.yml}'})
        base = yaml.safe_load((INFRA / 'kustomization.yaml').read_text())
        self.assertEqual(set(base['resources']), {str(p.relative_to(INFRA)) for p in INFRA.glob('**/app.yml')})
        overlay = yaml.safe_load((LIVE / 'infra/applications/kustomization.yaml').read_text())
        self.assertEqual(overlay['resources'], ['https://github.com/dmuiX/k3s-on-omv-infra.git//?ref=main'])
        bootstrap = (INFRA.parent / 'k3s-on-omv-bootstrap/ansible/roles/gitops_bootstrap/tasks/argocd.yml').read_text()
        self.assertIn('01-bootstrap/argocd-config/app.yml', bootstrap)
        self.assertIn('valuesObject', bootstrap)
        self.assertNotIn('/01-bootstrap/argocd-config/values.yml', bootstrap)

    @unittest.skipUnless(shutil.which('kustomize') or shutil.which('kubectl'), 'Kustomize is required')
    def test_private_patches_render_into_native_application_values(self):
        overlay_dir = public_path(LIVE, 'infra/applications')
        overlay = yaml.safe_load(public_path(overlay_dir, 'kustomization.yaml').read_text())
        expected = {
            'argocd-config': ('configs', 'cm', 'url'),
            'longhorn': ('defaultSettings', 'defaultDataPath'),
            'openbao': ('server', 'gateway', 'httpRoute', 'hosts'),
            'kube-prometheus-stack': ('grafana', 'grafana.ini', 'server', 'root_url'),
        }
        apps = render_kustomization(INFRA, INFRA)
        for name, keys in expected.items():
            app = next(a for a in apps if a['metadata']['name'] == name)
            patch = next(p for p in overlay['patches'] if p['target']['name'] == name)
            with self.subTest(application=name), tempfile.TemporaryDirectory(prefix='inline-values-') as tmp:
                root = Path(tmp).resolve()
                (root / 'app.yaml').write_text(yaml.safe_dump(app, sort_keys=False))
                operations = yaml.safe_load(public_path(overlay_dir, patch['path']).read_text())
                (root / 'private.yaml').write_text(yaml.safe_dump(operations, sort_keys=False))
                (root / 'kustomization.yaml').write_text(yaml.safe_dump({
                    'apiVersion': 'kustomize.config.k8s.io/v1beta1', 'kind': 'Kustomization',
                    'resources': ['app.yaml'], 'patches': [{**patch, 'path': 'private.yaml'}]}, sort_keys=False))
                rendered, = render_kustomization(root, root)
                values = rendered['spec']['sources'][0]['helm']['valuesObject']
                value = values
                for key in keys:
                    value = value[key]
                self.assertTrue(value)
                if name == 'openbao':
                    route, = [s for s in rendered['spec']['sources']
                              if s.get('path') == 'charts/web-access']
                    self.assertEqual(route['helm']['valueFiles'],
                                     ['$live/infra/openbao/web-access-values.yml'])
                else:
                    self.assertEqual(rendered['spec']['sources'][0]['helm']['valueFiles'],
                                     [f'$live/infra/{name}/values.yml'])
                for operation in operations:
                    self.assertTrue(operation['path'].startswith('/spec/sources/0/helm/valuesObject/'))

    @unittest.skipUnless(shutil.which('kustomize') or shutil.which('kubectl'), 'Kustomize is required')
    def test_full_private_overlay_builds_all_applications(self):
        directory = public_path(LIVE, 'infra/applications')
        overlay = yaml.safe_load(public_path(directory, 'kustomization.yaml').read_text())
        with tempfile.TemporaryDirectory(prefix='private-applications-') as tmp:
            root = Path(tmp).resolve()
            # Stage the validated public base without lifting Kustomize's load restrictor.
            (root / 'base.yaml').write_text(yaml.safe_dump_all(render_kustomization(INFRA, INFRA)))
            overlay['resources'] = ['base.yaml']
            for index, patch in enumerate(overlay['patches']):
                source = public_path(directory, patch['path'])
                patch['path'] = f'patch-{index}.yaml'
                (root / patch['path']).write_bytes(source.read_bytes())
            (root / 'kustomization.yaml').write_text(yaml.safe_dump(overlay, sort_keys=False))
            applications = render_kustomization(root, root)
            expected = [yaml.safe_load(public_path(INFRA, str(p.relative_to(INFRA))).read_text())
                        for p in INFRA.glob('**/app.yml')]
            identities = lambda docs: {(d['metadata']['namespace'], d['metadata']['name']) for d in docs}
            self.assertEqual(len(applications), len(expected))
            self.assertEqual(identities(applications), identities(expected))
            self.assertEqual(len(identities(applications)), len(applications))

    def test_grafana_rollout_fits_two_nodes_and_keeps_external_database(self):
        app = yaml.safe_load((INFRA / '09-kube-prometheus-stack/app.yml').read_text())
        grafana = app['spec']['sources'][0]['helm']['valuesObject']['grafana']
        self.assertEqual(grafana['replicas'], 2)
        self.assertEqual(grafana['deploymentStrategy'], {
            'type': 'RollingUpdate',
            'rollingUpdate': {'maxSurge': 0, 'maxUnavailable': 1},
        })
        self.assertFalse(grafana['persistence']['enabled'])
        self.assertEqual(grafana['podDisruptionBudget']['minAvailable'], 1)
        self.assertTrue(grafana['affinity']['podAntiAffinity']['requiredDuringSchedulingIgnoredDuringExecution'])
        patches = yaml.safe_load((LIVE / 'infra/applications/patches/kube-prometheus-stack.yaml').read_text())
        ini = next(p['value'] for p in patches if p['path'].endswith('/grafana/grafana.ini'))
        self.assertEqual(ini['database']['type'], 'postgres')
        self.assertEqual(ini['database']['name'], 'grafana')
        self.assertIn('$__file{', ini['database']['password'])

    def test_node_exporter_has_an_isolated_host_metrics_namespace(self):
        app = yaml.safe_load((INFRA / '09-kube-prometheus-stack/app.yml').read_text())
        exporter = app['spec']['sources'][0]['helm']['valuesObject']['prometheus-node-exporter']
        self.assertEqual(exporter['namespaceOverride'], 'node-exporter')
        self.assertEqual(exporter['resources']['requests']['memory'], '32Mi')
        self.assertEqual(exporter['resources']['limits']['memory'], '128Mi')
        self.assertFalse(exporter['containerSecurityContext']['allowPrivilegeEscalation'])
        self.assertEqual(exporter['containerSecurityContext']['capabilities']['drop'], ['ALL'])
        namespace = yaml.safe_load((INFRA / '09-kube-prometheus-stack/resources/node-exporter-namespace.yaml').read_text())
        self.assertEqual(namespace['metadata']['name'], exporter['namespaceOverride'])
        self.assertEqual(namespace['metadata']['labels']['pod-security.kubernetes.io/enforce'], 'privileged')
        monitoring = app['spec']['syncPolicy']['managedNamespaceMetadata']
        self.assertEqual(monitoring['labels']['pod-security.kubernetes.io/enforce'], 'restricted')

    def test_prometheus_backup_podconfig_uses_a_boolean(self):
        docs = yaml.safe_load_all((LIVE / 'infra/kube-prometheus-stack/prometheus-k8up-omv.yaml').read_text())
        config = next(d for d in docs if d['kind'] == 'PodConfig')
        self.assertIs(config['spec']['template']['spec']['securityContext']['runAsNonRoot'], True)

    def test_public_defaults_are_inline_and_private_values_are_component_local(self):
        referenced = {value.removeprefix('$live/') for app_path in INFRA.glob('**/app.yml')
                      for source in yaml.safe_load(app_path.read_text())['spec'].get('sources', [])
                      for value in source.get('helm', {}).get('valueFiles', [])}
        for repository in (INFRA, LIVE):
            for path in repository.glob('**/*values.y*ml'):
                if repository == INFRA and path.name == 'values.yaml' and (path.parent / 'Chart.yaml').exists():
                    continue
                if path == INFRA / '02-controllers/vault-secrets-operator/resources/required-values.yaml':
                    self.assertEqual(yaml.safe_load(path.read_text())['kind'], 'SecretTransformation')
                    continue
                if repository == LIVE:
                    relative = path.relative_to(LIVE)
                    if relative.parts[0] == 'apps':
                        continue
                    if str(relative) in referenced or str(relative) == 'infra/openbao/values.yml':
                        self.assertEqual(path.read_text().splitlines()[0],
                                         '# +argocd:skip-file-rendering')
                        continue
                self.assertIn('tests', path.parts, str(path))

    def test_namespace_metadata_has_exact_labels_and_one_steward(self):
        restricted = {'pod-security.kubernetes.io/enforce': 'restricted'}
        ambient = {**restricted, 'istio.io/dataplane-mode': 'ambient'}
        privileged = {'pod-security.kubernetes.io/enforce': 'privileged'}
        warnings = {'pod-security.kubernetes.io/warn': 'restricted',
                    'pod-security.kubernetes.io/audit': 'restricted'}
        expected = {
            'istio-gateway': ('letsencrypt-dns01-issuer', restricted),
            'istio-system': ('istio-core', privileged),
            'cert-manager': ('cert-manager', ambient),
            'cloudnative-pg': ('cloudnative-pg', ambient),
            'crossplane-system': ('crossplane', ambient),
            'k8up': ('k8up', ambient),
            'kyverno': ('kyverno', ambient),
            'longhorn': ('longhorn', {**privileged, **warnings}),
            'tetragon': ('tetragon', {**privileged, **warnings}),
            'trivy-operator': ('trivy-operator', ambient),
            'vault-secrets-operator': ('vault-secrets-operator', ambient),
            'openbao': ('openbao', ambient),
            'backup-validation': ('backup-validation', ambient),
            'kube-prometheus-stack': ('kube-prometheus-stack', ambient),
            'argocd': ('argocd-config', {**restricted, **warnings}),
        }
        expected_steward_annotations = {
            'istio-gateway': {
                'radarhq.io/ignore-checks': 'livenessProbeMissing,automountServiceAccountToken',
            },
            'cert-manager': {
                'radarhq.io/ignore-checks': 'livenessProbeMissing,readinessProbeMissing,automountServiceAccountToken',
            },
            'cloudnative-pg': {
                'radarhq.io/ignore-checks': 'automountServiceAccountToken',
            },
            'k8up': {
                'radarhq.io/ignore-checks': 'readinessProbeMissing,automountServiceAccountToken',
            },
            'kyverno': {
                'radarhq.io/ignore-checks': (
                    'livenessProbeMissing,readinessProbeMissing,'
                    'automountServiceAccountToken'
                ),
            },
            'longhorn': {
                'radarhq.io/ignore-checks': (
                    'privileged,privilegeEscalation,hostPID,dangerousCapabilities,'
                    'runAsRoot,sensitiveHostPath,gitops-unmanaged-workload,'
                    'cpuRequestMissing,memoryRequestMissing,memoryLimitMissing,missingPDB,'
                    'livenessProbeMissing,readinessProbeMissing,automountServiceAccountToken,'
                    'readOnlyRootFs,podHARisk'
                ),
            },
            'trivy-operator': {
                'radarhq.io/ignore-checks': 'automountServiceAccountToken',
            },
            'tetragon': {
                'radarhq.io/ignore-checks': (
                    'privileged,privilegeEscalation,insecureCapabilities,hostNetwork,'
                    'dangerousCapabilities,runAsRoot,sensitiveHostPath,readOnlyRootFs,'
                    'livenessProbeMissing,readinessProbeMissing,'
                    'automountServiceAccountToken,missingPDB,podHARisk'
                ),
            },
            'vault-secrets-operator': {
                'radarhq.io/ignore-checks': 'automountServiceAccountToken',
            },
            'openbao': {
                'radarhq.io/ignore-checks': 'livenessProbeMissing,automountServiceAccountToken,readOnlyRootFs',
            },
            'kube-prometheus-stack': {
                'radarhq.io/ignore-checks': (
                    'livenessProbeMissing,readinessProbeMissing,'
                    'automountServiceAccountToken,serviceNoMatchingPods'
                ),
            },
            'argocd': {
                'radarhq.io/ignore-checks': 'livenessProbeMissing,readinessProbeMissing,automountServiceAccountToken',
            },
        }
        stewards = {}
        for path in INFRA.glob('**/app.yml'):
            app = yaml.safe_load(path.read_text())
            policy = app['spec']['syncPolicy']
            if 'managedNamespaceMetadata' not in policy:
                continue
            namespace = app['spec']['destination']['namespace']
            self.assertNotIn(namespace, stewards)
            stewards[namespace] = app['metadata']['name']
            name, labels = expected[namespace]
            self.assertEqual(app['metadata']['name'], name)
            expected_metadata = {'labels': labels}
            if namespace in expected_steward_annotations:
                expected_metadata['annotations'] = expected_steward_annotations[namespace]
            self.assertEqual(policy['managedNamespaceMetadata'], expected_metadata)
            self.assertIn('CreateNamespace=true', policy['syncOptions'])
        self.assertEqual(set(stewards), set(expected))
        explicit = {}
        for path in INFRA.rglob('*'):
            if path.suffix not in ('.yaml', '.yml') or '.git' in path.parts or 'templates' in path.parts:
                continue
            for doc in yaml.safe_load_all(path.read_text()):
                if not isinstance(doc, dict) or doc.get('kind') != 'Namespace':
                    continue
                name = doc['metadata']['name']
                self.assertNotIn(name, explicit)
                explicit[name] = doc
        tekton_labels = {
            **restricted,
            'app.kubernetes.io/instance': 'default',
            'app.kubernetes.io/part-of': 'tekton-pipelines',
        }
        expected_explicit = {
            'kube-system': {**privileged, **warnings},
            'node-exporter': {**privileged, **warnings},
            'shutdown-pod-preview': restricted,
            'ci-builds': restricted,
            'tekton-pipelines': tekton_labels,
            'tekton-pipelines-resolvers': {**tekton_labels, 'app.kubernetes.io/component': 'resolvers'},
        }
        self.assertEqual(set(explicit), set(expected_explicit))
        expected_explicit_annotations = {
            'node-exporter': {
                'argocd.argoproj.io/sync-wave': '-20',
                'radarhq.io/ignore-checks': 'hostPID,hostNetwork,sensitiveHostPath',
            },
            'tekton-pipelines': {
                'radarhq.io/ignore-checks': 'automountServiceAccountToken',
            },
            'tekton-pipelines-resolvers': {
                'radarhq.io/ignore-checks': (
                    'livenessProbeMissing,readinessProbeMissing,'
                    'automountServiceAccountToken,secretInConfigMap'
                ),
            },
        }
        for name, doc in explicit.items():
            metadata = {'name': name, 'labels': expected_explicit[name]}
            if name in expected_explicit_annotations:
                metadata['annotations'] = expected_explicit_annotations[name]
            self.assertEqual(doc, {'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': metadata})
            self.assertNotIn(name, stewards)

    def test_vso_native_monitor_preserves_authentication_and_mesh_transport(self):
        app = yaml.safe_load((INFRA / '02-controllers/vault-secrets-operator/app.yml').read_text())
        source = app['spec']['sources'][0]
        self.assertEqual(source['targetRevision'], '2.0.0')
        values = source['helm']['valuesObject']
        self.assertEqual(values['telemetry']['serviceMonitor'], {'enabled': True})
        self.assertTrue(values['defaultVaultConnection']['enabled'])
        self.assertFalse(values['defaultAuthMethod']['enabled'])
        monitoring = yaml.safe_load((INFRA / '09-kube-prometheus-stack/app.yml').read_text())
        for consumer in (app, monitoring):
            self.assertEqual(consumer['spec']['syncPolicy']['managedNamespaceMetadata']['labels']
                             ['istio.io/dataplane-mode'], 'ambient')
        prometheus = monitoring['spec']['sources'][0]['helm']['valuesObject']['prometheus']['prometheusSpec']
        self.assertFalse(prometheus['serviceMonitorSelectorNilUsesHelmValues'])


if __name__ == '__main__':
    unittest.main()
