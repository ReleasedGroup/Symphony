"""Local contract tests; run with Python 3, bash, jq and git."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile

import package

# Synthetic plan identifier for temporary offline test packages only.
TEST_TRACKING_ID = "pid-offline-fixture-partnercenter"


class MarketplacePackageTest(unittest.TestCase):
    def setUp(self):
        self.template = package.main_template()
        self.ui = package.ui()
        self.bootstrap = package.ROOT / 'bootstrap.sh'

    def test_dashboard_workflow_editor(self):
        subprocess.run(['node', str(package.ROOT / 'test-workflow-view.cjs')], check=True)

    def test_dashboard_live_log_lifecycle(self):
        subprocess.run(['node', str(package.ROOT / 'test-log-view.cjs')], check=True)

    def test_rates_and_historical_event_times(self):
        subprocess.run(['node', str(package.ROOT / 'test-rates-view.cjs')], check=True)

    def test_workspace_preflight_exercises_real_codex_mcp_operations(self):
        container = package.ROOT.parent / 'container'
        script = (container / 'check-codex-worktree.sh').read_text()
        self.assertIn('trap ', script)
        probe = (container / 'check-workspace-tools.py').read_text()
        for value in ('thread/start', 'workspace-write', 'mcpServer/tool/call', 'write_file', 'read_file', '../outside.txt', '.git'):
            self.assertIn(value, probe)
        self.assertIn('check-workspace-tools.py', script)

    def test_scoped_workflow_and_reporting_edits_use_the_operator_gateway(self):
        script = self.bootstrap.read_text()
        self.assertIn('request_header -X-Symphony-Options-Proof', script)
        self.assertIn('@operatorSettings path /api/v1/workflow /api/v1/workflow/validate /api/v1/reporting-options', script)
        matcher = next(line.split() for line in script.splitlines() if line.strip().startswith('@operatorSettings path '))
        self.assertIn('/api/v1/appearance', matcher)
        self.assertIn('request_header @operatorSettings X-Symphony-Options-Proof {env.SYMPHONY_OPTIONS_PROOF}', script)
        self.assertIn('reverse_proxy symphony-mp-auth:4180', script)
        self.assertIn('target=/config/installed-WORKFLOW.md,readonly', script)
        self.assertIn('MarketplaceReporting__InstalledWorkflowPath=/config/installed-WORKFLOW.md', script)
        self.assertIn('SYMPHONY_WORKFLOW_PATH=/var/lib/symphony/config/WORKFLOW.md', script)
        self.assertIn('MarketplaceReporting__ProofHash=$options_hash', script)
        self.assertNotIn('MarketplaceReporting__Proof=$options_proof', script)

    def test_chatgpt_install_omits_the_model_secret_and_validates_legacy_api_key_installs(self):
        fields = {e['name']: e for step in self.ui['parameters']['steps'] for e in step['elements']}
        self.assertEqual(self.template['parameters']['codexAuthentication']['defaultValue'], 'apiKey')
        for name in ('codexApiKey', 'codexSecret', 'publisherSecret'):
            self.assertIn("equals(steps('identity').codexAuthentication, 'apiKey')", fields[name]['visible'])
        secret = next(r for r in self.template['resources'] if r['type'].endswith('vaults/secrets') and 'codex-api-key' in r['name'])
        self.assertIn("equals(parameters('codexAuthentication'), 'apiKey')", secret['condition'])
        self.assertEqual(self.validate(dict(codexAuthentication='chatgpt', codexSecret='', publisherSecret='')).returncode, 0)
        self.assertNotEqual(self.validate(dict(codexSecret='')).returncode, 0)
        self.assertNotEqual(self.validate(dict(codexAuthentication='unknown')).returncode, 0)

    def test_writer_may_share_the_setup_pat_or_use_a_dedicated_reference(self):
        tracker = self.config()["githubSecret"]
        self.assertEqual(self.validate({"githubWriteSecret": tracker + "/" + "a" * 32}).returncode, 0)
        writer = tracker.rsplit("/", 1)[0] + "/reviewed-writer"
        self.assertEqual(self.validate({"githubWriteSecret": writer}).returncode, 0)
        self.assertNotEqual(self.validate({"githubWriteSecret": writer, "publisherSecret": writer}).returncode, 0)
        for name in ('codexSecret', 'oidcSecret', 'leaseSecret'):
            self.assertNotEqual(self.validate({"githubWriteSecret": self.config()[name]}).returncode, 0)
        self.assertNotEqual(self.validate({"githubPublicationMode": "external", "githubWriteSecret": writer}).returncode, 0)
        self.assertNotEqual(self.validate({"githubPublicationMode": "unknown"}).returncode, 0)

    def test_publication_uses_the_setup_token_by_default_and_preserves_external_publication(self):
        params = self.template['parameters']
        fields = {e['name']: e for step in self.ui['parameters']['steps'] for e in step['elements']}
        self.assertEqual(params['githubPublicationMode']['defaultValue'], 'vm')
        self.assertEqual(fields['githubPublicationMode']['defaultValue'], 'From this VM')
        self.assertIn("githubPublicationMode, 'vm'", fields['githubWriteSecret']['visible'])
        source = self.bootstrap.read_text()
        start = source.index('publication_mode=$(p ')
        block = source[start:source.index('mv /run/symphony-publication/writer.new', start)]
        block = block.replace('/run/symphony-publication/writer.new', 'writer.new')
        fixture = """set -eu
gh=setup-fixture
p() { jq -er "$1" config.json; }
secret() { test "$1" = .githubWriteSecret; printf '%s' override-fixture; }
"""
        for record, expected in [({'githubPublicationMode': 'vm'}, 'setup-fixture'),
                                 ({'githubPublicationMode': 'vm', 'githubWriteSecret': 'override'}, 'override-fixture'),
                                 ({'githubPublicationMode': 'external'}, ''), ({}, ''),
                                 ({'githubWriteSecret': 'legacy-override'}, 'override-fixture')]:
            with self.subTest(record=record), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                (path / 'config.json').write_text(json.dumps(record))
                result = subprocess.run(['bash', '-c', fixture + block], cwd=path, capture_output=True, text=True)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
                self.assertEqual((path / 'writer.new').read_text(), expected)

    def test_wizard_uses_installer_instructions_and_limits(self):
        step = next(step for step in self.ui['parameters']['steps'] if step['name'] == 'workflow')
        fields = {field['name']: field for field in step['elements']}
        params = self.template['parameters']
        self.assertTrue(fields['workflowInstructions']['multiLine'])
        validation = fields['workflowInstructions']['constraints']
        self.assertRegex('First line.\n\n- Second line.', validation['regex'])
        self.assertNotRegex('\t \n', validation['regex'])
        self.assertTrue(validation['validationMessage'])
        self.assertEqual(fields['workflowInstructions']['defaultValue'], package.DEFAULT_INSTRUCTIONS)
        self.assertEqual(params['workflowInstructions']['defaultValue'], package.DEFAULT_INSTRUCTIONS)
        for name, default in [('pollSeconds', 600), ('maxAgents', 5), ('maxTurns', 20), ('turnSeconds', 3600)]:
            self.assertEqual(int(fields[name]['defaultValue']), default)
            self.assertEqual(params[name]['defaultValue'], default)
        self.assertEqual(self.validate(dict(workflowInstructions='A multiline prompt.\n---\n$example', maxTurns=7)).returncode, 0)
        self.assertEqual(self.validate().returncode, 0)  # Older deployment record.

    def config(self):
        image = 'ghcr.io/example/symphony@sha256:' + 'a' * 64
        return dict(fqdn='sym-example.australiaeast.cloudapp.azure.com',
                    tenantId='11111111-1111-1111-1111-111111111111',
                    entraClientId='22222222-2222-2222-2222-222222222222',
                    identityClientId='33333333-3333-3333-3333-333333333333',
                    entraOperatorGroupId='44444444-4444-4444-4444-444444444444',
                    githubOwner='ReleasedGroup', githubRepo='Symphony',
                    baseBranch='releases/v1.2', labels=['symphony-approved','Type: Delivery'],
                    pollSeconds=600, turnSeconds=1800, stallSeconds=300, maxAgents=1,
                    symphonyImage=image, oauthImage=image, caddyImage=image,
                    **{name+'Secret': f'https://vault-example.vault.azure.net/secrets/{name}'
                       for name in ['github','codex','oidc','lease']})

    def validate(self, overrides=None, remove=None):
        config = self.config()
        config.update(overrides or {})
        if remove:
            config.pop(remove)
        env = {**os.environ, 'SYMPHONY_CONFIG_B64':base64.b64encode(json.dumps(config).encode()).decode()}
        return subprocess.run(['bash', self.bootstrap, '--validate-only'], env=env,
                              text=True, capture_output=True, check=False)

    def test_wizard_binds_every_parameter_except_the_legacy_direct_arm_signing_key(self):
        self.assertEqual(set(self.template['parameters']) - {'leaseSigningKey'}, set(self.ui['parameters']['outputs']))
        self.assertEqual(self.template['parameters']['leaseSigningKey']['defaultValue'], '')
        for key in package.INTEGERS:
            self.assertIn('int(',self.ui['parameters']['outputs'][key])
        self.assertEqual(set(self.template['outputs']), {'portalUrl', 'apiBaseUrl',
                         'healthUrl', 'entraRedirectUri', 'vmName', 'generatedLeaseSecretUri'})
        self.assertIn('/api/v1',self.template['outputs']['apiBaseUrl']['value'])
        self.assertIn('/oauth2/callback',self.template['outputs']['entraRedirectUri']['value'])
        dns = f"reference(resourceId('Microsoft.Network/publicIPAddresses', variables('ip')), '{package.NETWORK}').dnsSettings.fqdn"
        for name in ('portalUrl', 'apiBaseUrl', 'healthUrl', 'entraRedirectUri'):
            self.assertTrue(self.template['outputs'][name]['value'].startswith('[uri('))
            self.assertIn(dns, self.template['outputs'][name]['value'])
        self.assertIn(dns, self.template['resources'][-1]['properties']['source']['script'])

    def test_rendered_size_selector_drives_vm(self):
        with tempfile.TemporaryDirectory() as output:
            subprocess.run([sys.executable, str(package.ROOT / 'package.py'), '--tracking-id', TEST_TRACKING_ID, '--out', output], check=True)
            with zipfile.ZipFile(Path(output) / 'symphony-marketplace.zip') as archive:
                self.assertCountEqual(archive.namelist(), ['mainTemplate.json', 'createUiDefinition.json'])
                template = json.loads(archive.read('mainTemplate.json'))
                wizard = json.loads(archive.read('createUiDefinition.json'))['parameters']
        hosting = next(step for step in wizard['steps'] if step['name'] == 'hosting')
        selector = next(item for item in hosting['elements'] if item['name'] == 'vmSize')
        param = template['parameters']['vmSize']
        self.assertEqual(selector['type'], 'Microsoft.Compute.SizeSelector')
        self.assertEqual(selector['osPlatform'], 'Linux')
        self.assertEqual(selector['recommendedSizes'][0], 'Standard_D2as_v6')
        self.assertEqual(param['defaultValue'], selector['recommendedSizes'][0])
        self.assertEqual(param['allowedValues'], selector['constraints']['allowedSizes'])
        self.assertEqual(param['allowedValues'], [f'Standard_D{n}as_v6' for n in (2, 4, 8, 16, 32, 48, 64, 96)])
        self.assertNotIn('Standard_D2as_v5', param['allowedValues'])
        self.assertNotIn('Standard_D2ps_v5', param['allowedValues'])
        self.assertEqual(wizard['outputs']['vmSize'], "[steps('hosting').vmSize]")
        vm = next(r for r in template['resources'] if r['type'] == 'Microsoft.Compute/virtualMachines')
        self.assertEqual(vm['properties']['hardwareProfile']['vmSize'], "[parameters('vmSize')]")

        self.assertEqual(vm['properties']['storageProfile']['diskControllerType'], 'NVMe')
        nic = next(r for r in template['resources'] if r['type'] == 'Microsoft.Network/networkInterfaces')
        self.assertTrue(nic['properties']['enableAcceleratedNetworking'])

    def test_dns_check_uses_selected_context_and_requires_positive_result(self):
        fields = {e['name']: e for step in self.ui['parameters']['steps'] for e in step['elements']}
        request = fields['dnsAvailability']['request']
        self.assertEqual(request['method'], 'GET')
        self.assertIn("subscription().id, '/providers/Microsoft.Network/locations/', location()", request['path'])
        self.assertIn('CheckDnsNameAvailability?api-version=2024-05-01&domainNameLabel=', request['path'])
        self.assertIn("encodeUriComponent(steps('hosting').dnsLabel)", request['path'])
        syntax, check = fields['dnsLabel']['constraints']['validations']
        self.assertRegex('sym-preview', syntax['regex'])
        for invalid in ('ab', 'a' * 64, 'Bad_name', 'ends-'):
            self.assertNotRegex(invalid, syntax['regex'])
        self.assertEqual(check['isValid'], "[equals(steps('hosting').dnsAvailability.available, true)]")
        self.assertIn("if(equals(steps('hosting').dnsAvailability.available, false)", check['message'])
        self.assertNotIn('dnsAvailability', self.ui['parameters']['outputs'])

    def test_inbound_network_and_persistence_contract(self):
        resources = self.template['resources']
        nsg = next(r for r in resources if r['type'].endswith('/networkSecurityGroups'))
        rules = [r['properties'] for r in nsg['properties']['securityRules']]
        self.assertEqual({r['destinationPortRange'] for r in rules if r['access']=='Allow'}, {'80','443'})
        self.assertEqual(rules[-1]['access'],'Deny')
        vm = next(r for r in resources if r['type'].endswith('/virtualMachines'))
        self.assertTrue(vm['properties']['osProfile']['linuxConfiguration']['disablePasswordAuthentication'])
        self.assertEqual(vm['properties']['storageProfile']['osDisk']['deleteOption'],'Detach')
        self.assertEqual(vm['identity']['type'], 'UserAssigned')
        run = resources[-1]['properties']
        self.assertTrue(run['treatFailureAsDeploymentFailure'])
        self.assertFalse(run['asyncExecution'])
        entry = (package.ROOT / 'install-image.sh').read_bytes()
        self.assertEqual(entry, base64.b64decode(self.template['variables']['bootstrap']))
        self.assertIn(b'docker cp "$container:/opt/symphony/marketplace-host/."', entry)
        self.assertNotIn('markdownProfileExport', self.template['variables'])

    def test_template_authenticates_host_programs_before_execution(self):
        manifest = base64.b64decode(self.template['variables']['hostManifest'])
        subprocess.run(['sha256sum', '--strict', '--check', '--quiet', '-'], input=manifest, cwd=package.ROOT, check=True)
        self.assertEqual({line.split()[1].decode() for line in manifest.splitlines()}, set(package.HOST_COMPONENTS))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('apt-get', 'docker'):
                stub = root / name
                stub.write_text('#!/bin/sh\nexit 0\n' if name == 'apt-get' else
                                '#!/bin/sh\ncase "$1" in\ncreate) echo fixture;;\n'
                                'cp) cp "$FIXTURE_RELEASE"/* "$3";;\nesac\n')
                stub.chmod(0o755)
            release = root / 'release'
            release.mkdir()
            for name in package.HOST_COMPONENTS:
                (release / name).write_bytes((package.ROOT / name).read_bytes())
            marker = root / 'ran'
            (release / 'bootstrap.sh').write_text('touch "$FIXTURE_MARKER"\n')
            env = dict(os.environ, PATH=str(root) + ':' + os.environ['PATH'], FIXTURE_RELEASE=str(release),
                       SYMPHONY_CONFIG_B64=base64.b64encode(json.dumps(self.config()).encode()).decode(),
                       SYMPHONY_HOST_MANIFEST_B64=base64.b64encode(manifest).decode(), FIXTURE_MARKER=str(marker))
            result = subprocess.run(['bash', package.ROOT / 'install-image.sh'], env=env, capture_output=True)
            self.assertEqual(result.returncode, 3)
            self.assertIn(b'matching release image digest', result.stderr)
            self.assertFalse(marker.exists())

    def test_wizard_deploys_with_azure_recovery_public_key(self):
        wizard = self.ui['parameters']
        hosting = next(step for step in wizard['steps'] if step['name'] == 'hosting')
        control = next(c for c in hosting['elements'] if c['name'] == 'recoverySsh')
        self.assertEqual(control['type'], 'Microsoft.Compute.CredentialsCombo')
        self.assertEqual(control['osPlatform'], 'Linux')
        self.assertTrue(control['options']['hidePassword'])
        self.assertTrue(control['constraints']['required'])
        public = wizard['outputs']['sshPublicKey']
        resource = wizard['outputs']['recoverySshKeyResourceId']
        self.assertEqual(public, "[coalesce(steps('hosting').recoverySsh.sshPublicKey, '')]")
        self.assertIn('recoverySsh.generateNewSshKey', resource)
        self.assertIn('/providers/Microsoft.Compute/sshPublicKeys/', resource)
        self.assertIn('resourceGroup().name', resource)
        self.assertIn('recoverySsh.sshKeyName', resource)
        self.assertNotIn('privateKey', json.dumps(wizard['outputs']))
        vm = next(r for r in self.template['resources'] if r['type'] == 'Microsoft.Compute/virtualMachines')
        keys = vm['properties']['osProfile']['linuxConfiguration']['ssh']['publicKeys']
        username = next(c for c in hosting['elements'] if c['name'] == 'recoveryAdminUsername')
        self.assertEqual(username['type'], 'Microsoft.Compute.UserNameTextBox')
        self.assertNotIn('defaultValue', username)
        self.assertEqual(self.template['parameters']['recoveryAdminUsername']['defaultValue'], 'symphonyops')
        self.assertEqual(vm['properties']['osProfile']['adminUsername'], "[parameters('recoveryAdminUsername')]")
        self.assertEqual(keys[0]['path'], "[format('/home/{0}/.ssh/authorized_keys', parameters('recoveryAdminUsername'))]")
        expression = keys[0]['keyData']
        self.assertIn("empty(trim(parameters('sshPublicKey')))", expression)
        self.assertIn("reference(parameters('recoverySshKeyResourceId'), '2024-03-01').publicKey", expression)
        self.assertIn("concat('ssh-rsa '", expression)
        self.assertIn("concat('ssh-ed25519 '", expression)
        self.assertEqual(self.template['parameters']['recoverySshKeyResourceId']['defaultValue'], '')
        self.assertNotIn('generateKeyPair', json.dumps(self.template))

    def test_no_secrets_in_ui_and_zip_is_reproducible(self):
        for key in [*package.SECRET_INPUTS, 'publisherSecret', 'githubWriteSecret']:
            field = self.template['parameters'][key]
            self.assertEqual(field.get('defaultValue'),'')
            self.assertEqual(field['type'], 'secureString')
            self.assertIn('URL',field['metadata']['description'].replace('URI','URL'))
        with tempfile.TemporaryDirectory() as d:
            a,b = [Path(d)/x for x in ['a','b']]
            for path in [a,b]:
                subprocess.run([sys.executable,package.ROOT/'package.py','--tracking-id', TEST_TRACKING_ID, '--out',path],check=True)
            self.assertEqual((a/'symphony-marketplace.zip').read_bytes(),(b/'symphony-marketplace.zip').read_bytes())
            with zipfile.ZipFile(a/'symphony-marketplace.zip') as archive:
                self.assertEqual(set(archive.namelist()), {'mainTemplate.json','createUiDefinition.json'})

    def test_literal_tracking_resource_is_an_empty_attribution_deployment(self):
        template = json.loads(package.files(tracking_id=TEST_TRACKING_ID)['mainTemplate.json'])
        deployments = {r['name']: r for r in template['resources'] if r['type'] == 'Microsoft.Resources/deployments'}
        self.assertEqual(set(deployments), {TEST_TRACKING_ID})
        marker = deployments[TEST_TRACKING_ID]
        self.assertNotIn('condition', marker)
        self.assertEqual(marker['properties']['mode'], 'Incremental')
        self.assertEqual(marker['properties']['template']['resources'], [])
        for invalid in ('', ' pid-invalid', "[parameters('trackingId')]", 'pid-' + 'a' * 61):
            with self.assertRaises(ValueError):
                package.files(tracking_id=invalid)

    def test_release_uses_dedicated_marketplace_package(self):
        workflow = package.ROOT.parents[1] / '.github/workflows/release-packages.yml'
        assignments = [line.strip() for line in workflow.read_text().splitlines()
                       if line.strip().startswith('repository="ghcr.io/')]
        self.assertEqual(assignments, ['repository="ghcr.io/${GITHUB_REPOSITORY,,}-marketplace"'])

    def test_release_tag_versions_for_bundles_and_container(self):
        parser = package.ROOT.parent / 'package' / 'release-version.py'
        for tag, prefix, suffix in (
            ('V0.1.29', '0.1.29', ''), ('v1.2.3', '1.2.3', ''),
            ('1.2.3', '1.2.3', ''), ('V1.2.3-RC.1', '1.2.3', 'RC.1'),
            ('v1.2.3-' + 'a' * 121, '1.2.3', 'a' * 121),
        ):
            with self.subTest(tag=tag):
                result = subprocess.run([sys.executable, parser, tag], check=True, capture_output=True, text=True)
                version = f'{prefix}-{suffix}' if suffix else prefix
                self.assertEqual(result.stdout.splitlines(),
                                 [f'version={version}', f'version_prefix={prefix}', f'version_suffix={suffix}'])
        for tag in ('', 'vv1.2.3', 'v1.2', 'v1.2.3-', '1.2.3+build', 'V1.2.3\n', 'v1.2.3-' + 'a' * 122):
            with self.subTest(tag=tag):
                result = subprocess.run([sys.executable, parser, tag], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Invalid release tag', result.stderr)
                self.assertEqual(result.stdout, '')

    def test_failed_anonymous_check_retries_without_publishing(self):
        workflow = (package.ROOT.parents[1] / '.github/workflows/release-packages.yml').read_text()
        verify = workflow.split('\n  verify-container:\n', 1)[1].split('\n  package-azure-marketplace:', 1)[0]
        self.assertIn('needs: [resolve-release, publish-container]', verify)
        self.assertIn('needs.publish-container.outputs.image', verify)
        self.assertIn('pull --platform linux/amd64 "$ref"', verify)
        self.assertNotIn(' push ', verify)
        self.assertNotIn('docker build', verify)
        self.assertIn('SYMPHONY_IMAGE: ${{ needs.verify-container.outputs.image }}', workflow)

    def test_image_defaults_for_local_and_release_zips(self):
        release_image = 'ghcr.io/releasedgroup/symphony-marketplace@sha256:' + 'f' * 64
        for configured in (None, release_image):
            with self.subTest(release_image=bool(configured)), tempfile.TemporaryDirectory() as d:
                args = ['--symphony-image', configured] if configured else []
                subprocess.run([sys.executable, package.ROOT / 'package.py', '--tracking-id', TEST_TRACKING_ID, '--out', d, *args], check=True)
                with zipfile.ZipFile(Path(d) / 'symphony-marketplace.zip') as archive:
                    template = json.loads(archive.read('mainTemplate.json'))
                    ui = json.loads(archive.read('createUiDefinition.json'))
                fields = {c['name']: c for step in ui['parameters']['steps'] for c in step['elements']}
                for name, expected in {'symphonyImage': configured, 'caddyImage': package.CADDY_IMAGE,
                                       'oauthImage': package.OAUTH_IMAGE}.items():
                    self.assertEqual(fields[name].get('defaultValue'), expected)
                    self.assertEqual(template['parameters'][name].get('defaultValue'), expected)
                    self.assertTrue(fields[name]['constraints']['required'])
                    if expected is not None:
                        self.assertRegex(expected, package.IMAGE)
        for invalid in ('ghcr.io/releasedgroup/symphony-marketplace:latest', 'ghcr.io/releasedgroup/symphony-marketplace@sha256:123'):
            with self.assertRaises(ValueError):
                package.files(invalid, tracking_id=TEST_TRACKING_ID)

    def test_provisioning_secrets_flow_only_from_secure_inputs_to_vault(self):
        resources = self.template['resources']
        step = next(s for s in self.ui['parameters']['steps'] if s['name'] == 'identity')
        fields = {c['name']:c for c in step['elements']}
        self.assertTrue(fields['credentialMode']['toolTip'].strip())
        outputs = self.ui['parameters']['outputs']
        run = resources[-1]
        script = run['properties']['source']['script']
        for key, (value, secret, _) in package.SECRET_INPUTS.items():
            self.assertEqual(self.template['parameters'][value]['type'],'secureString')
            if key == 'leaseSecret':
                self.assertNotIn(value, fields)
                self.assertNotIn(value, outputs)
            else:
                self.assertEqual(fields[value]['type'],'Microsoft.Common.PasswordBox')
                self.assertFalse(fields[value].get('options', {}).get('hideConfirmation', False))
                self.assertTrue(fields[value]['label']['confirmPassword'])
                self.assertIn("'provision'",fields[value]['visible'])
            self.assertIn("'existing'",fields[key]['visible'])
            if key != 'leaseSecret':
                self.assertIn("'provision'",outputs[value])
            target = next(r for r in resources if r['type'].endswith('/vaults/secrets')
                          and secret in r['name'])
            self.assertEqual(target['properties']['value'], f"[parameters('{value}')]")
            self.assertIn("'provision'",target['condition'])
            self.assertNotIn(f"parameters('{value}')", script)
            self.assertNotIn(value, json.dumps(self.template['outputs']))
            self.assertIn(f".vaultUri, 'secrets/{secret}')", script)
            self.assertIn(f"parameters('{key}')",script)
            self.assertTrue(any(secret in dep for dep in run['dependsOn']))

    def test_generated_lease_scopes_and_exact_wizard_routes(self):
        wizard = self.ui['parameters']
        fields = {e['name']: e for step in wizard['steps'] for e in step['elements']}
        self.assertEqual(fields['dispatchMode']['defaultValue'], 'Standalone')
        self.assertEqual(self.template['parameters']['dispatchMode']['defaultValue'], 'standalone')
        self.assertEqual(self.template['parameters']['dispatchMode']['allowedValues'], ['standalone', 'managed'])
        managed = "equals(steps('identity').dispatchMode, 'managed')"
        provision_managed = f"and({managed}, equals(steps('identity').credentialMode, 'provision'))"
        self.assertEqual(fields['leaseKeyMode']['defaultValue'], 'Generate a new key')
        self.assertEqual(fields['leaseKeyMode']['visible'], f'[{provision_managed}]')
        self.assertEqual(fields['leaseKeyMode']['constraints']['required'], fields['leaseKeyMode']['visible'])
        self.assertEqual(wizard['outputs']['leaseKeyMode'],
                         f"[if({provision_managed}, steps('identity').leaseKeyMode, 'existing')]")
        self.assertEqual(fields['leaseSecret']['visible'], fields['leaseSecret']['constraints']['required'])
        self.assertIn(managed, fields['leaseSecret']['visible'])
        self.assertIn(provision_managed, fields['leaseKeyHelp']['visible'])
        self.assertIn("steps('identity').leaseKeyMode, 'existing'", fields['leaseSecret']['visible'])
        resources = self.template['resources']
        generator = next(r for r in resources if r['type'] == package.SCRIPT_TYPE)
        condition = ("[and(equals(parameters('dispatchMode'), 'managed'), equals(parameters('credentialMode'), 'provision'), "
                     "equals(parameters('leaseKeyMode'), 'generate'))]")
        self.assertEqual(generator['condition'], condition)
        writer = next(r for r in resources if r['name'] == "[variables('leaseWriter')]")
        self.assertEqual(writer['condition'], condition)
        supplied = next(r for r in resources if r['name'].endswith("'/lease-signing-key')]"))
        self.assertEqual(supplied['condition'], condition.replace("'generate'", "'supplied'"))
        script = resources[-1]['properties']['source']['script']
        self.assertIn("'dispatchMode', parameters('dispatchMode')", script)
        self.assertIn("'leaseSecret', if(equals(parameters('dispatchMode'), 'standalone'), '',", script)
        self.assertEqual(generator['properties']['cleanupPreference'], 'Always')
        self.assertNotIn('outputs', generator['properties'])
        self.assertIn('leaseWriter', json.dumps(generator['identity']))
        self.assertNotIn('leaseWriter', json.dumps(next(r for r in resources if r['type'] == 'Microsoft.Compute/virtualMachines')))
        roles = [r for r in resources if r['type'] == 'Microsoft.Authorization/roleAssignments' and r['condition'] == condition]
        self.assertEqual(len([r for r in resources if r['type'] == package.VAULT_TYPE]), 1)
        self.assertEqual(len(roles), 1)
        self.assertEqual(roles[0]['scope'], "[concat('Microsoft.KeyVault/vaults/', variables('vault'), '/secrets/generated-lease-signing-key')]")
        self.assertIn(package.SECRETS_OFFICER_ROLE, roles[0]['properties']['roleDefinitionId'])
        self.assertEqual(roles[0]['dependsOn'], [
            "[resourceId('Microsoft.KeyVault/vaults', variables('vault'))]",
            "[resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', variables('leaseWriter'))]"])
        self.assertIn("generated-lease-signing-key", str(generator['dependsOn']))
        self.assertIn(package.SCRIPT_TYPE, json.dumps(resources[-1]['dependsOn']))
        self.assertEqual(self.template['outputs']['generatedLeaseSecretUri']['condition'], condition)
        self.assertIn("variables('vault')", self.template['outputs']['generatedLeaseSecretUri']['value'])
        self.assertEqual(self.template['parameters']['leaseKeyMode']['defaultValue'], 'supplied')

    def test_lease_generator_executes_and_preserves_an_existing_secret(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            secret = path / 'simulated-vault'
            (path / 'az').write_text("""#!/bin/bash
[[ " $* " == *" --name generated-lease-signing-key "* ]] || exit 9
if [[ "$3" == show ]]; then
    if [[ -n "$READ_ERROR" || ! -f "$SIMULATED_VAULT" ]]; then
        printf 'ERROR: (%s) fixture\n' "${READ_ERROR:-SecretNotFound}" >&2
        exit 1
    fi
    key=$(cat "$SIMULATED_VAULT")
    if [[ "$key" == pending ]]; then echo pending
    elif [[ "${#key}" == 64 ]]; then echo ready
    else echo false; fi
    exit 0
fi
[[ "$3" == set ]] || exit 8
while [[ "$1" != --file && $# -gt 1 ]]; do shift; done
[[ "$1" == --file && "$3" == --output && "$4" == none ]] || exit 9
cp -- "$2" "$SIMULATED_VAULT"
""")
            (path / 'sleep').write_text('#!/bin/bash\nexit 0\n')
            for tool in ('az', 'sleep'):
                (path / tool).chmod(0o700)
            env = {**os.environ, 'PATH': f"{path}{os.pathsep}{os.environ['PATH']}",
                   'SYMPHONY_LEASE_VAULT': 'symleaseexample', 'SIMULATED_VAULT': str(secret)}
            script = next(r['properties']['scriptContent'] for r in self.template['resources']
                          if r['type'] == package.SCRIPT_TYPE)
            def run(environment=env):
                return subprocess.run(['bash', '-s'], input=script, text=True,
                                      capture_output=True, env=environment, check=False)

            first = run()
            self.assertEqual((first.returncode, first.stdout, first.stderr), (0, '', ''))
            key = secret.read_text()
            self.assertRegex(key, r'^[a-f0-9]{64}$')
            second = run()
            self.assertEqual((second.returncode, second.stdout, second.stderr), (0, '', ''))
            self.assertEqual(secret.read_text(), key)
            secret.write_text('pending')  # Recover an interrupted older Marketplace installation.
            self.assertEqual(run().returncode, 0)
            self.assertRegex(secret.read_text(), r'^[a-f0-9]{64}$')
            secret.write_text('invalid')
            self.assertEqual(run().returncode, 4)
            self.assertEqual(secret.read_text(), 'invalid')
            secret.unlink()
            for error in ('Forbidden', 'VaultNotFound', 'TooManyRequests'):
                failure = run({**env, 'READ_ERROR': error})
                self.assertEqual(failure.returncode, 3)
                self.assertFalse(secret.exists())
                self.assertNotIn(key, failure.stdout + failure.stderr)

    def test_new_identity_and_vault_are_opt_in_and_the_grant_is_vault_scoped(self):
        resources = self.template['resources']
        vault = next(r for r in resources if r['type'] == package.VAULT_TYPE)
        identity = next(r for r in resources if r['type'] == package.IDENTITY_TYPE)
        role = next(r for r in resources if r['type'] == 'Microsoft.Authorization/roleAssignments')
        self.assertEqual(self.template['parameters']['credentialMode']['defaultValue'],'existing')
        self.assertTrue(vault['properties']['enableRbacAuthorization'])
        self.assertTrue(vault['properties']['enablePurgeProtection'])
        self.assertFalse(vault['properties']['enabledForTemplateDeployment'])
        self.assertEqual(role['scope'], "[concat('Microsoft.KeyVault/vaults/', variables('vault'))]")
        self.assertIn(package.VAULT_ACCESS_ROLE, role['properties']['roleDefinitionId'])
        self.assertEqual(role['properties']['principalId'],
            "[if(equals(parameters('credentialMode'), 'provision'), "
            "reference(resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', "
            f"variables('managedIdentity')), '{package.IDENTITY}').principalId, null())]")
        for r in [vault, identity, role]:
            self.assertEqual(r['condition'], "[equals(parameters('credentialMode'), 'provision')]")
        self.assertIn('extensionResourceId',json.dumps(resources[-1]['dependsOn']))
        expected_identity = ("if(equals(parameters('credentialMode'), 'provision'), "
                             "resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', "
                             "variables('managedIdentity')), parameters('identityResourceId'))")
        vm = next(r for r in resources if r['type'] == 'Microsoft.Compute/virtualMachines')
        self.assertIn(expected_identity, vm['identity']['userAssignedIdentities'])
        self.assertIn(f"reference({expected_identity}, '{package.IDENTITY}').clientId",
                      resources[-1]['properties']['source']['script'])

    def test_validated_normal_config_and_limits(self):
        cases = [{},dict(pollSeconds=30,turnSeconds=60,stallSeconds=30,maxAgents=5),
                 dict(pollSeconds=3600,turnSeconds=7200,stallSeconds=3600,maxAgents=1)]
        for config in cases:
            result = self.validate(config)
            self.assertEqual(result.returncode,0,result.stderr)

    def test_dispatch_mode_validation_and_legacy_install_record(self):
        self.assertEqual(self.validate({'dispatchMode': 'standalone'}, remove='leaseSecret').returncode, 0)
        self.assertEqual(self.validate({'dispatchMode': 'standalone', 'leaseSecret': ''}).returncode, 0)
        self.assertNotEqual(self.validate({'dispatchMode': 'standalone'}).returncode, 0)
        for mode in ('managed', None, 'unknown', '', False):
            with self.subTest(mode=mode):
                self.assertNotEqual(self.validate({'dispatchMode': mode}, remove='leaseSecret').returncode, 0)
                self.assertEqual(self.validate({'dispatchMode': mode}).returncode == 0, mode == 'managed')
        self.assertEqual(self.validate().returncode, 0)
        self.assertNotEqual(self.validate(remove='leaseSecret').returncode, 0)

    def test_dispatch_migration_preserves_install_settings_and_can_be_replayed_or_rolled_back(self):
        script = package.ROOT / 'migrate-standalone.sh'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            launcher = path / 'start'
            source = self.bootstrap.read_text().split("<<'RUN'\n", 1)[1].split('\nRUN\n', 1)[0] + '\n'
            launcher.write_text(source)
            publisher = path / 'github_publication.py'
            publisher.write_bytes((package.ROOT / 'github_publication.py').read_bytes())
            context = path / 'workspace_context.py'
            context.write_bytes((package.ROOT / 'workspace_context.py').read_bytes())
            helper = path / 'git_reconciliation.py'
            release_helper = (package.ROOT / helper.name).read_bytes()
            config = path / 'config.json'
            original = {**self.config(), 'dispatchMode': 'managed'}
            original_bytes = json.dumps(original).encode()
            config.write_bytes(original_bytes)

            release = 'ghcr.io/example/symphony@sha256:' + 'b' * 64
            def run(action, image=None):
                argument = (release if action == 'apply' else '') if image is None else image
                return subprocess.run(['bash', '-c', 'source "$1"; migrate_files "$2" "$3" "$4" "$5" "$6" "$7"',
                    '--', script, action, path, launcher, self.bootstrap, argument, publisher], capture_output=True)

            launcher.write_text(source + '# local edit\n')
            self.assertNotEqual(run('apply').returncode, 0)
            self.assertEqual(config.read_bytes(), original_bytes)
            launcher.write_text(source)
            for _ in range(2):
                self.assertEqual(run('apply').returncode, 0)
                self.assertEqual(helper.read_bytes(), release_helper)
                self.assertEqual(json.loads(config.read_bytes()), {**original, 'dispatchMode': 'standalone',
                                 'leaseSecret': '', 'githubPublicationMode': 'vm', 'symphonyImage': release})
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            standalone = config.read_bytes()
            installed_publisher = publisher.read_bytes()
            installed_context = context.read_bytes()
            helper.write_bytes(release_helper + b'# local edit\n')
            self.assertNotEqual(run('rollback').returncode, 0)
            self.assertEqual(config.read_bytes(), standalone)
            helper.write_bytes(release_helper)
            context.write_bytes(installed_context + b'# local edit\n')
            self.assertNotEqual(run('rollback').returncode, 0)
            self.assertEqual(config.read_bytes(), standalone)
            context.write_bytes(installed_context)
            publisher.write_bytes(installed_publisher + b'# local edit\n')
            self.assertNotEqual(run('rollback').returncode, 0)
            self.assertEqual(config.read_bytes(), standalone)
            publisher.write_bytes(installed_publisher)
            self.assertNotEqual(run('apply', original['symphonyImage']).returncode, 0)
            self.assertEqual(config.read_bytes(), standalone)
            config.write_text(json.dumps({**original, 'githubRepo': 'changed'}))
            self.assertNotEqual(run('rollback').returncode, 0)
            self.assertEqual(json.loads(config.read_bytes())['githubRepo'], 'changed')
            config.write_bytes(standalone)
            for _ in range(2):
                self.assertEqual(run('rollback').returncode, 0)
                self.assertEqual(config.read_bytes(), original_bytes)
                self.assertEqual(launcher.read_text(), source)
                self.assertEqual(context.read_bytes(), installed_context)
                self.assertFalse(helper.exists())
            # A stopped service interrupted between the two replacements can retry.
            self.assertEqual(run('apply').returncode, 0)
            self.assertEqual(config.read_bytes(), standalone)

    def test_launcher_resolves_a_signing_key_only_for_managed_dispatch(self):
        source = self.bootstrap.read_text()
        start = source.index('dispatch_mode=$(p ')
        dispatch = source[start:source.index('symphony=$(p .symphonyImage)', start)]
        fixture = """set -eu
tmp=.
fqdn=fixture
p() { jq -er "$1" config.json; }
secret() { echo "$1" >> vault-reads; printf '%s' "$FIXTURE_KEY"; }
"""
        for record in ({'dispatchMode': 'standalone'}, {'dispatchMode': 'managed'}, {}, {'dispatchMode': 'invalid'}):
            with self.subTest(record=record), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                (path / 'config.json').write_text(json.dumps(record))
                (path / 'generation').write_text('fixture-generation\n')
                key = 'fixture' * 6
                env = {**os.environ, 'FIXTURE_KEY': key}
                result = subprocess.run(['bash', '-c', fixture + dispatch], cwd=path,
                                        capture_output=True, text=True, env=env)
                self.assertNotIn(key, result.stdout + result.stderr)
                if record.get('dispatchMode') == 'invalid':
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((path / 'dispatch.env').exists())
                elif record.get('dispatchMode') == 'standalone':
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual((path / 'dispatch.env').read_text(), 'ManagedLease__Enabled=false\n')
                    self.assertFalse((path / 'vault-reads').exists())
                else:
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual((path / 'vault-reads').read_text(), '.leaseSecret\n')
                    lease_env = (path / 'dispatch.env').read_text().splitlines()
                    self.assertIn('ManagedLease__Enabled=true', lease_env)
                    self.assertIn('ManagedLease__GenerationId=fixture-generation', lease_env)
                    self.assertIn('ManagedLease__SigningKeyReference=$MARKETPLACE_LEASE_KEY', lease_env)
                    self.assertIn('MARKETPLACE_LEASE_KEY=' + key, lease_env)
                    env['FIXTURE_KEY'] = 'pending'
                    self.assertNotEqual(subprocess.run(['bash', '-c', fixture + dispatch], cwd=path,
                                        capture_output=True, env=env).returncode, 0)

    def test_invalid_config_reports_stage_without_input_values(self):
        result = self.validate(dict(labels=['sensitive-fixture-marker!']))
        self.assertEqual(result.returncode, 1)
        self.assertIn('failed during validate configuration', result.stderr)
        self.assertNotIn('sensitive-fixture-marker', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_invalid_config_fails_before_install(self):
        for labels in ([], ['bug'], ['symphony']):
            self.assertEqual(self.validate(dict(labels=labels)).returncode, 0)
        cases = [dict(labels='bug'),dict(labels=['symphony-approved']*2),
                 dict(labels=['symphony-approved','bad\nlabel']),dict(stallSeconds=1801),
                 dict(turnSeconds=7201),dict(maxAgents=6),dict(pollSeconds=29),dict(pollSeconds=30.5),
                 dict(maxTurns=0),dict(maxTurns=1.5),dict(maxTurns=2**31),dict(workflowInstructions=' \n'),dict(workflowInstructions=[]),
                 dict(githubOwner='github.com/other'),dict(githubRepo='x/other'),
                 dict(baseBranch='foo/../main'),dict(baseBranch='main@{1}'),dict(baseBranch='HEAD'),
                 dict(symphonyImage='ghcr.io/example/symphony:latest'),
                 dict(oidcSecret='https://evil.example/secrets/key'),
                 dict(leaseSecret=self.config()['oidcSecret']),
                 dict(fqdn='x.cloudapp.azure.com.evil.example'),dict(tenantId='common'),dict(entraOperatorGroupId='*')]
        for config in cases:
            with self.subTest(config=config):
                self.assertNotEqual(self.validate(config).returncode,0)
        self.assertNotEqual(self.validate(remove='githubSecret').returncode,0)

    def test_codex_preflight_and_secret_free_mount(self):
        s = self.bootstrap.read_text()
        config = s.split("<<'CODEX_CONFIG'\n", 1)[1].split('\nCODEX_CONFIG\n', 1)[0]
        options = tomllib.loads(config)
        self.assertEqual(options['model_provider'], 'marketplace_openai')
        self.assertNotIn('forced_login_method', options)
        self.assertEqual(options['model_providers'][options['model_provider']], {
            'name': 'OpenAI API', 'base_url': 'https://api.openai.com/v1',
            'env_key': 'OPENAI_API_KEY', 'wire_api': 'responses',
            'requires_openai_auth': False, 'supports_websockets': False,
        })
        self.assertEqual(options['sandbox_mode'], 'workspace-write')
        self.assertEqual(options['approval_policy'], 'never')
        self.assertFalse(options['sandbox_workspace_write']['network_access'])
        self.assertIn('OPENAI_API_KEY', options['shell_environment_policy']['exclude'])
        self.assertNotIn('$codex', config)
        self.assertIn('target=/config/installed-codex.toml,readonly', s)
        self.assertIn('MarketplaceReporting__InstalledCodexPath=/config/installed-codex.toml', s)
        self.assertIn('SYMPHONY_HOST_SETTINGS=/var/lib/symphony/config/appsettings.json', s)
        self.assertIn('/api/v1/config/* /api/v1/logs /api/v1/logs/*', s)
        self.assertIn('CODEX_HOME=$codex_home', s)
        self.assertIn('OPENAI_API_KEY=$codex', s)
        preflight = s.split('if ! "${offline[@]}"', 1)[1].split('\nfi\n', 1)[0]
        self.assertIn('offline=(docker run --rm --network none --cap-drop ALL', s)
        self.assertIn('/opt/symphony/marketplace-storage.sh --prepare-instance', preflight)
        self.assertIn('/opt/symphony/check-codex-worktree.sh /var/lib/symphony/workspaces/worktrees', preflight)
        for mount in ('data_mount', 'codex_state', 'codex_mount', 'policy_mount', 'worker_mount', 'catalog_mount'):
            self.assertIn(f'--mount "${mount}"', preflight)
            self.assertIn(f'--mount "${mount}"', s.split('docker run -d --name symphony-mp-engine', 1)[1].split('docker create', 1)[0])
        self.assertIn('codex app-server --help', preflight)
        self.assertIn('codex features list', preflight)
        self.assertNotIn('engine.env', preflight)
        self.assertLess(s.index('codex features list'), s.index('codex=$(secret .codexSecret)'))
        self.assertLess(s.index('codex features list'), s.index('docker run -d --name symphony-mp-engine'))

    def test_runtime_keeps_gate_and_unpublished_engine_port(self):
        s = self.bootstrap.read_text()
        self.assertIn('ManagedLease__Enabled=true',s)
        self.assertIn('install --marketplace-workflow',s)
        self.assertIn('169.254.169.254/32 -j DROP',s)
        self.assertIn('== 401',s)
        self.assertIn('https://login.microsoftonline.com/$tenant/v2.0',s)
        self.assertIn('--skip-jwt-bearer-tokens=true',s)
        self.assertIn('--allowed-group="$operators" --oidc-groups-claim=groups',s)
        self.assertIn('--bearer-token-login-fallback=false',s)
        self.assertIn('respond @crossOrigin 403',s)
        self.assertIn('respond @missingOrigin 403',s)
        self.assertNotIn('socket', ''.join(line for line in s.splitlines() if line.startswith('  -v')))
        self.assertNotIn('-p 8080:',s)
        subprocess.run(['bash','-n',self.bootstrap],check=True)
        inner = s.split("<<'RUN'\n",1)[1].split('\nRUN\n',1)[0]
        subprocess.run(['bash','-n'],input=inner,text=True,check=True)


if __name__ == '__main__':
    unittest.main()
