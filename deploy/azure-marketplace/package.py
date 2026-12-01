#!/usr/bin/env python3
"""Generate the Marketplace solution template and its matching Azure portal UI."""
import argparse
import base64
import hashlib
import json
import re
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parent
HOST_COMPONENTS = ("bootstrap.sh", "docs_draft_broker.py", "docs_intake.py", "docs_isolation.py",
                   "docs_service.py", "github_publication.py", "git_reconciliation.py", "markdown_drafts.py", "tool-catalog.json",
                   "workspace_broker.py", "workspace_policy.py", "workspace_context.py", "workspace-checks.sh",
                   "install-updater.sh", "marketplace_update.py", "credential_rotation.py", "credential_vault.py", "update_feed.py", "update_host.py", "update_volume.py")
DEFAULT_INSTRUCTIONS = (ROOT.parent / 'package' / 'default-instructions.md').read_text(encoding='utf-8').strip()
NETWORK = '2024-05-01'
COMPUTE = '2024-11-01'
IDENTITY = '2024-11-30'
VAULT = '2025-05-01'
IDENTITY_TYPE = 'Microsoft.ManagedIdentity/userAssignedIdentities'
VAULT_TYPE = 'Microsoft.KeyVault/vaults'
VAULT_ACCESS_ROLE = '4633458b-17de-408a-b874-0445c86b69e6'
SECRETS_OFFICER_ROLE = 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7'
SCRIPT_TYPE = 'Microsoft.Resources/deploymentScripts'
# Official upstream Linux/amd64 manifests, verified in their registries.
CADDY_IMAGE = 'docker.io/library/caddy@sha256:fc9cbc100585871d18d4e451cca7021785c90a7006087427ae5ceb3e4efe6424'
OAUTH_IMAGE = 'quay.io/oauth2-proxy/oauth2-proxy@sha256:01da265f8e371e6d3043b97829e171f3e4d53f9dc3817be15fb4fc29c92fe2a6'
# Dasv6 requires Gen2, NVMe and accelerated networking.
VM_SIZES = [f'Standard_D{cores}as_v6' for cores in (2, 4, 8, 16, 32, 48, 64, 96)]
RECOMMENDED_SIZES = ['Standard_D2as_v6', 'Standard_D4as_v6']
SECRET_INPUTS = {
    'githubSecret': ('githubToken', 'github-token', 'GitHub fine-grained token'),
    'codexSecret': ('codexApiKey', 'codex-api-key', 'OpenAI project API key'),
    'oidcSecret': ('entraClientSecret', 'entra-client-secret', 'Entra application client secret'),
    'leaseSecret': ('leaseSigningKey', 'lease-signing-key', 'Managed lease signing key'),
}
SPECS = {
    'dnsLabel': ('DNS label', 'Choose a unique label for the public Azure DNS name; this is used in the Entra callback.', None, r'^[a-z][a-z0-9-]{1,61}[a-z0-9]$', 'hosting'),
    'sshPublicKey': ('Recovery SSH public key', 'Generate a key in Azure or supply an existing public key. This plan opens no SSH port.', None, None, 'hosting'),
    'identityResourceId': ('User-assigned identity resource ID', 'Existing identity with read access to the selected Key Vault secrets.', None, r'^/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[^/]+/providers/Microsoft.ManagedIdentity/userAssignedIdentities/[^/]+$', 'identity'),
    'entraClientId': ('Entra application client ID', 'Single-tenant app with assignment required and the Web callback registered. See setup guide.', None, r'^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$', 'identity'),
    'entraOperatorGroupId': ('Entra operator group object ID', 'Only principals with this immutable group ID in their signed Entra token can use the portal or API.', None, r'^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$', 'identity'),
    'githubSecret': ('GitHub token secret URL', 'HTTPS Key Vault secret URI. Enter the reference, not the token.', None, None, 'identity'),
    'codexSecret': ('Codex API key secret URL', 'HTTPS Key Vault secret URI. Enter the reference, not the key.', None, None, 'identity'),
    'oidcSecret': ('Entra client secret URL', 'HTTPS Key Vault secret URI. Enter the reference, not the secret.', None, None, 'identity'),
    'leaseSecret': ('Managed lease signing secret URL', 'Existing controller signing key, minimum 32 characters. Enter its Key Vault URI only.', None, None, 'identity'),
    'publisherSecret': ('Optional draft publisher PAT secret URL', 'Key Vault secret URI for a separate, single-repository draft publisher PAT. Leave blank to disable the profile.', '', None, 'identity'),
    'githubWriteSecret': ('Override the GitHub publication token (optional)', 'Leave blank to use the GitHub token supplied during setup. To use another repository-scoped token, enter its Key Vault secret URI.', '', None, 'identity'),
    'githubOwner': ('GitHub owner', 'GitHub organisation or account name.', None, r'^[A-Za-z0-9][A-Za-z0-9-]{0,38}$', 'workflow'),
    'githubRepo': ('GitHub repository', 'Repository name, without owner or URL. Deploy a separate instance per repository.', None, r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$', 'workflow'),
    'baseBranch': ('Base branch', 'The existing branch from which Symphony creates worktrees.', 'main', r'^[A-Za-z0-9][A-Za-z0-9/_.-]{0,127}$', 'workflow'),
    'executionLabels': ('Execution labels', 'Enter the queue labels that eligible issues must carry, separated by commas. Leave blank to poll all issues matching the workflow filters.', 'symphony', r'^$|^[A-Za-z0-9][A-Za-z0-9_.: -]{0,49}(,[A-Za-z0-9][A-Za-z0-9_.: -]{0,49}){0,9}$', 'workflow'),
    'pollSeconds': ('Polling interval in seconds', '30 to 3600 seconds.', '600', r'^[1-9][0-9]{1,3}$', 'workflow'),
    'turnSeconds': ('Agent turn timeout in seconds', '60 to 7200 seconds.', '3600', r'^[1-9][0-9]{1,3}$', 'workflow'),
    'stallSeconds': ('Stall timeout in seconds', '30 to 3600 seconds and no greater than the turn timeout.', '300', r'^[1-9][0-9]{1,3}$', 'workflow'),
    'maxAgents': ('Maximum concurrent agents', 'One to five on this single-VM plan.', '5', r'^[1-5]{1}$', 'workflow'),
    'maxTurns': ('Maximum turns per run', 'Positive number of Codex turns per issue run.', '20', r'^[1-9][0-9]{0,9}$', 'workflow'),
    'workflowInstructions': ('Worker instructions', 'Markdown prompt for the configured repository. You can edit it in the Symphony dashboard after deployment.', DEFAULT_INSTRUCTIONS, None, 'workflow'),
    'symphonyImage': ('Symphony container image', 'Trusted, accessible Linux/amd64 registry image with @sha256 digest. Build from the reviewed fork.', None, None, 'images'),
    'caddyImage': ('Caddy container image', 'Trusted, accessible Linux/amd64 Caddy 2 image with @sha256 digest.', CADDY_IMAGE, None, 'images'),
    'oauthImage': ('OAuth2 Proxy container image', 'Trusted, accessible Linux/amd64 image with @sha256 digest and the documented flags.', OAUTH_IMAGE, None, 'images'),
}
SECRET = r'^https://[a-z0-9-]{3,24}\.vault\.azure\.net/secrets/[A-Za-z0-9-]{1,127}(/[0-9a-fA-F]{32})?$'
IMAGE = r'^[a-z0-9]+([.:-][a-z0-9]+)+(/[a-z0-9]+([._-][a-z0-9]+)*)+@sha256:[a-f0-9]{64}$'
INTEGERS = {'pollSeconds': (30, 3600), 'turnSeconds': (60, 7200), 'stallSeconds': (30, 3600), 'maxAgents': (1, 5),
            'maxTurns': (1, 2_147_483_647)}


def expr(src):
    return '[' + src + ']'


def p(name):
    return f"parameters('{name}')"


def v(name):
    return f"variables('{name}')"


def rid(typ, name):
    return f"resourceId('{typ}', {v(name)})"


def public_ip_fqdn():
    return f"reference({rid('Microsoft.Network/publicIPAddresses', 'ip')}, '{NETWORK}').dnsSettings.fqdn"


def vault_secret_uri(name):
    return f"uri(reference({rid(VAULT_TYPE, 'vault')}, '{VAULT}').vaultUri, 'secrets/{name}')"


def arm_string(text):
    return "'" + text.replace("'", "''") + "'"


def provision_lease_key(mode):
    return (f"and(equals({p('dispatchMode')}, 'managed'), equals({p('credentialMode')}, 'provision'), "
            f"equals({p('leaseKeyMode')}, '{mode}'))")


def resources():
    loc = expr(p('location'))
    nsg_type, ip_type, vnet_type, nic_type = [
        'Microsoft.Network/' + kind for kind in ('networkSecurityGroups', 'publicIPAddresses', 'virtualNetworks', 'networkInterfaces')]
    vm_type = 'Microsoft.Compute/virtualMachines'

    def res(typ, api, name, props, deps=(), **kw):
        return dict(type=typ, apiVersion=api, name=expr(name), location=loc,
                    **({'dependsOn': [expr(dep) for dep in deps]} if deps else {}),
                    properties=props, **kw)

    def rule(name, port, priority, source='Internet', access='Allow'):
        return dict(name=name, properties=dict(protocol='Tcp' if access == 'Allow' else '*',
                    sourcePortRange='*', destinationPortRange=port, sourceAddressPrefix=source,
                    destinationAddressPrefix='*', access=access, priority=priority, direction='Inbound'))

    nsg = rid(nsg_type, 'nsg')
    ip = rid(ip_type, 'ip')
    net = rid(vnet_type, 'vnet')
    nic = rid(nic_type, 'nic')
    vm = rid(vm_type, 'vm')
    new = f"equals({p('credentialMode')}, 'provision')"
    identity = rid(IDENTITY_TYPE, 'managedIdentity')
    vault = rid(VAULT_TYPE, 'vault')
    generate = provision_lease_key('generate')
    supplied_lease = provision_lease_key('supplied')
    api_key = f"equals({p('codexAuthentication')}, 'apiKey')"
    resolved_identity = f"if({new}, {identity}, {p('identityResourceId')})"
    yield res(IDENTITY_TYPE, IDENTITY, v('managedIdentity'), {}, condition=expr(new))
    vault_properties = dict(
        tenantId=expr('subscription().tenantId'), sku=dict(family='A', name='standard'), accessPolicies=[],
        enableRbacAuthorization=True, enableSoftDelete=True, enablePurgeProtection=True,
        enabledForTemplateDeployment=False, enabledForDeployment=False, enabledForDiskEncryption=False)
    yield res(VAULT_TYPE, VAULT, v('vault'), vault_properties, condition=expr(new))
    role = f"guid({vault}, {identity}, '{VAULT_ACCESS_ROLE}')"
    yield dict(type='Microsoft.Authorization/roleAssignments', apiVersion='2022-04-01',
        name=expr(role), condition=expr(new), scope=expr(f"concat('{VAULT_TYPE}/', {v('vault')})"),
        dependsOn=[expr(vault), expr(identity)], properties=dict(
            roleDefinitionId=expr(f"subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{VAULT_ACCESS_ROLE}')"),
            principalType='ServicePrincipal',
            principalId=expr(f"if({new}, reference({identity}, '{IDENTITY}').principalId, null())")))
    vault_ready = [f"extensionResourceId({vault}, 'Microsoft.Authorization/roleAssignments', {role})"]
    for key, (value, name, _) in SECRET_INPUTS.items():
        typ = f'{VAULT_TYPE}/secrets'
        condition = supplied_lease if key == 'leaseSecret' else f'and({new}, {api_key})' if key == 'codexSecret' else new
        yield dict(type=typ, apiVersion=VAULT, condition=expr(condition),
            name=expr(f"concat({v('vault')}, '/{name}')"), dependsOn=[expr(vault)],
            properties=dict(value=expr(p(value))))
        slot = f"resourceId('{typ}', {v('vault')}, '{name}')"
        vault_ready.append(slot)
        if key != 'leaseSecret':
            # Dashboard writes are limited to this installed provider secret.
            grant = f"guid({slot}, {identity}, '{SECRETS_OFFICER_ROLE}')"
            yield dict(type='Microsoft.Authorization/roleAssignments', apiVersion='2022-04-01',
                name=expr(grant), condition=expr(condition), scope=expr(f"concat('{VAULT_TYPE}/', {v('vault')}, '/secrets/{name}')"),
                dependsOn=[expr(slot), expr(identity)], properties=dict(
                    roleDefinitionId=expr(f"subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{SECRETS_OFFICER_ROLE}')"),
                    principalType='ServicePrincipal',
                    principalId=expr(f"if({new}, reference({identity}, '{IDENTITY}').principalId, null())")))
            vault_ready.append(f"extensionResourceId({slot}, 'Microsoft.Authorization/roleAssignments', {grant})")
    # Azure accepts a role assignment at the named secret scope before its first version exists.
    slot_name = 'generated-lease-signing-key'
    slot = f"resourceId('{VAULT_TYPE}/secrets', {v('vault')}, '{slot_name}')"
    writer = rid(IDENTITY_TYPE, 'leaseWriter')
    yield res(IDENTITY_TYPE, IDENTITY, v('leaseWriter'), {}, condition=expr(generate))
    role_name = f"guid({slot}, {writer}, '{SECRETS_OFFICER_ROLE}')"
    writer_grant = f"extensionResourceId({slot}, 'Microsoft.Authorization/roleAssignments', {role_name})"
    yield dict(type='Microsoft.Authorization/roleAssignments', apiVersion='2022-04-01',
        name=expr(role_name), condition=expr(generate),
        scope=expr(f"concat('{VAULT_TYPE}/', {v('vault')}, '/secrets/{slot_name}')"),
        dependsOn=[expr(vault), expr(writer)], properties=dict(
            roleDefinitionId=expr(f"subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{SECRETS_OFFICER_ROLE}')"),
            principalType='ServicePrincipal',
            principalId=expr(f"if({generate}, reference({writer}, '{IDENTITY}').principalId, null())")))
    yield res(SCRIPT_TYPE, '2023-08-01', v('leaseScript'), dict(
        azCliVersion='2.85.0', timeout='PT15M', cleanupPreference='Always', retentionInterval='P1D',
        environmentVariables=[dict(name='SYMPHONY_LEASE_VAULT', value=expr(v('vault')))],
        scriptContent=(ROOT / 'provision_lease_key.sh').read_text()),
        (writer_grant,), kind='AzureCLI', condition=expr(generate),
        identity={'type': 'UserAssigned', 'userAssignedIdentities': expr(f'createObject({writer}, createObject())')})
    vault_ready.append(rid(SCRIPT_TYPE, 'leaseScript'))
    # Azure generates the key after Review + create. If the portal supplies
    # only the new resource ID, read its public property (never generate in ARM).
    supplied = p('sshPublicKey')
    from_resource = f"reference({p('recoverySshKeyResourceId')}, '2024-03-01').publicKey"
    key = f"if(and(empty(trim({supplied})), not(empty({p('recoverySshKeyResourceId')}))), {from_resource}, trim({supplied}))"
    # The credentials control documents a bare base64 RSA value as well as
    # accepting complete OpenSSH public keys. Prefix only recognised blobs.
    key_data = expr(f"if(startsWith({key}, 'AAAAB3NzaC1yc2E'), concat('ssh-rsa ', {key}), "
                    f"if(startsWith({key}, 'AAAAC3NzaC1lZDI1NTE5'), concat('ssh-ed25519 ', {key}), {key}))")
    yield res(nsg_type, NETWORK, v('nsg'), dict(securityRules=[
        rule('http-for-acme-and-redirect', '80', 100),
        rule('https-entra-gateway', '443', 110),
        rule('block-all-other-ingress', '*', 120, '*', 'Deny')]))
    yield res(ip_type, NETWORK, v('ip'), dict(publicIPAllocationMethod='Static', publicIPAddressVersion='IPv4',
              dnsSettings=dict(domainNameLabel=expr(p('dnsLabel')))), sku=dict(name='Standard'))
    yield res(vnet_type, NETWORK, v('vnet'), dict(addressSpace=dict(addressPrefixes=['10.62.0.0/24']),
              subnets=[dict(name='app', properties=dict(addressPrefix='10.62.0.0/26'))]))
    yield res(nic_type, NETWORK, v('nic'), dict(
        enableAcceleratedNetworking=True, networkSecurityGroup=dict(id=expr(nsg)), ipConfigurations=[dict(name='app', properties=dict(
            privateIPAllocationMethod='Dynamic', publicIPAddress=dict(id=expr(ip)), subnet=dict(
                id=expr(f"resourceId('{vnet_type}/subnets', {v('vnet')}, 'app')"))))]), (nsg, ip, net))
    yield res(vm_type, COMPUTE, v('vm'), dict(
        hardwareProfile=dict(vmSize=expr(p('vmSize'))),
        osProfile=dict(computerName=expr(v('vm')), adminUsername=expr(p('recoveryAdminUsername')),
            linuxConfiguration=dict(disablePasswordAuthentication=True,
                ssh=dict(publicKeys=[dict(path=expr(f"format('/home/{{0}}/.ssh/authorized_keys', {p('recoveryAdminUsername')})"), keyData=key_data)]))),
        storageProfile=dict(
            diskControllerType='NVMe',
            imageReference=dict(publisher='Canonical', offer='ubuntu-24_04-lts', sku='server', version='latest'),
            osDisk=dict(createOption='FromImage', diskSizeGB=128, deleteOption='Detach',
                        managedDisk=dict(storageAccountType='Premium_LRS'))),
        networkProfile=dict(networkInterfaces=[dict(id=expr(nic), properties=dict(primary=True))]),
        securityProfile=dict(securityType='TrustedLaunch', uefiSettings=dict(secureBootEnabled=True, vTpmEnabled=True))),
        (nic, identity), identity={'type': 'UserAssigned', 'userAssignedIdentities': expr(f"createObject({resolved_identity}, createObject())")})
    config = {
        'fqdn': public_ip_fqdn(), 'tenantId': 'subscription().tenantId', 'dispatchMode': p('dispatchMode'),
        'githubPublicationMode': p('githubPublicationMode'), 'codexAuthentication': p('codexAuthentication'),
        'updateChannel': p('updateChannel'), 'maintenanceStartUtc': p('maintenanceStartUtc'),
        'maintenanceDurationMinutes': p('maintenanceDurationMinutes'),
        'identityClientId': f"reference({resolved_identity}, '{IDENTITY}').clientId",
        'labels': f"if(empty({p('executionLabels')}), json('[]'), split({p('executionLabels')}, ','))",
        **{x: p(x) for x in SPECS if x not in {'dnsLabel', 'sshPublicKey', 'identityResourceId', 'executionLabels', *SECRET_INPUTS}},
        **{key: f"if({new}, {vault_secret_uri(name)}, {p(key)})"
           for key, (_, name, _) in SECRET_INPUTS.items()},
    }
    config['codexSecret'] = f"if({api_key}, {config['codexSecret']}, '')"
    generated_uri = vault_secret_uri('generated-lease-signing-key')
    supplied_uri = vault_secret_uri('lease-signing-key')
    config['leaseSecret'] = (f"if(equals({p('dispatchMode')}, 'standalone'), '', "
                             f"if({generate}, {generated_uri}, if({supplied_lease}, {supplied_uri}, {p('leaseSecret')})))")
    kv = ', '.join(f"'{key}', {value}" for key,value in config.items())
    prefix = base64.b64encode(b"#!/bin/bash\nexport SYMPHONY_HOST_MANIFEST_B64='").decode()
    config_prefix = base64.b64encode(b"'\nexport SYMPHONY_CONFIG_B64='").decode()
    suffix = base64.b64encode(b"'\n").decode()
    inline = expr(f"concat(base64ToString('{prefix}'), {v('hostManifest')}, base64ToString('{config_prefix}'), base64(string(createObject({kv}))), "
                  f"base64ToString('{suffix}'), base64ToString({v('bootstrap')}))")
    yield res(f'{vm_type}/runCommands', COMPUTE, f"concat({v('vm')}, '/configure')", dict(
        source=dict(script=inline), asyncExecution=False, timeoutInSeconds=1800,
        treatFailureAsDeploymentFailure=True), (vm, *vault_ready))


def main_template(symphony_image=None):
    params = dict(location=dict(type='string', defaultValue=expr('resourceGroup().location'),
                               metadata=dict(description='Azure public-cloud deployment region.')))
    for key, (label, tip, value, _, _) in SPECS.items():
        param = dict(type='int' if key in INTEGERS else 'string', metadata=dict(description=tip))
        if key in INTEGERS:
            param['minValue'], param['maxValue'] = INTEGERS[key]
        if value is not None:
            param['defaultValue'] = int(value) if key in INTEGERS else value
        params[key] = param
    if symphony_image:
        params['symphonyImage']['defaultValue'] = symphony_image
    params['vmSize'] = dict(type='string', defaultValue=RECOMMENDED_SIZES[0], allowedValues=VM_SIZES,
                            metadata=dict(description='Compatible Linux virtual machine size.'))
    params['recoveryAdminUsername'] = dict(type='string', defaultValue='symphonyops', minLength=1, maxLength=32,
        metadata=dict(description='Linux administrator account for recovery with the supplied SSH public key.'))
    params['sshPublicKey']['defaultValue'] = ''
    params['recoverySshKeyResourceId'] = dict(type='string', defaultValue='',
        metadata=dict(description='Azure SSH public key resource ID. Used only if no public key text is supplied.'))
    params['credentialMode'] = dict(type='string', defaultValue='existing', allowedValues=['provision', 'existing'])
    params['updateChannel'] = dict(type='string', defaultValue='manual', allowedValues=['manual', 'latest', 'patch'],
        metadata=dict(description='Opt in to verified Symphony GitHub releases during a daily maintenance window.'))
    params['maintenanceStartUtc'] = dict(type='string', defaultValue='02:00', minLength=5, maxLength=5,
        metadata=dict(description='Daily maintenance start in UTC, HH:MM.'))
    params['maintenanceDurationMinutes'] = dict(type='int', defaultValue=120, allowedValues=[60, 120, 240, 360],
        metadata=dict(description='Minutes available to drain an instance before deferring the update.'))
    params['codexAuthentication'] = dict(type='string', defaultValue='apiKey', allowedValues=['apiKey', 'chatgpt'],
        metadata=dict(description='Use an OpenAI API key or connect a ChatGPT subscription in Symphony after deployment.'))
    params['dispatchMode'] = dict(type='string', defaultValue='standalone', allowedValues=['standalone', 'managed'],
        metadata=dict(description='Standalone polls GitHub on startup. Managed requires signed renewals from your controller.'))
    params['githubPublicationMode'] = dict(type='string', defaultValue='vm', allowedValues=['vm', 'external'],
        metadata=dict(description='The VM publishes GitHub actions from Worker instructions automatically. External publication uses an operator environment.'))
    params['leaseKeyMode'] = dict(type='string', defaultValue='supplied',
        allowedValues=['generate', 'existing', 'supplied'],
        metadata=dict(description='Generate in the application vault, use an existing secret URI, or supply the legacy secure parameter.'))
    for key, (value, _, label) in SECRET_INPUTS.items():
        params[key]['defaultValue'] = ''
        params[value] = dict(type='secureString', defaultValue='', metadata=dict(description=label))
    for key in (*SECRET_INPUTS, 'publisherSecret', 'githubWriteSecret'):
        params[key]['type'] = 'secureString'
    params['identityResourceId']['defaultValue'] = ''
    n = lambda suffix: expr(f"concat('sym-', uniqueString(resourceGroup().id), '-{suffix}')")
    variables = {name: n(name) for name in ['nsg','ip','vnet','nic','vm']}
    variables.update(managedIdentity=n('identity'), vault=expr("concat('sym', uniqueString(resourceGroup().id))"))
    variables.update(leaseWriter=n('lease-writer'), leaseScript=n('lease-key-init'))
    variables['bootstrap'] = base64.b64encode((ROOT/'install-image.sh').read_bytes()).decode()
    manifest = ''.join(f"{hashlib.sha256((ROOT / name).read_bytes()).hexdigest()}  {name}\n" for name in HOST_COMPONENTS)
    variables['hostManifest'] = base64.b64encode(manifest.encode()).decode()
    origin = f"format('https://{{0}}/', {public_ip_fqdn()})"
    outputs = {}
    for name, path in [('portalUrl','/'),('apiBaseUrl','/api/v1'),('healthUrl','/api/v1/health'),
                       ('entraRedirectUri','/oauth2/callback')]:
        outputs[name] = dict(type='string', value=expr(f"uri({origin}, '{path}')"))
    outputs['vmName'] = dict(type='string', value=expr(v('vm')))
    outputs['generatedLeaseSecretUri'] = dict(type='string', condition=expr(provision_lease_key('generate')),
        value=expr(vault_secret_uri('generated-lease-signing-key')))
    return {'$schema': 'https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#',
            'contentVersion':'1.0.0.0','parameters':params,'variables':variables,
            'resources':list(resources()),'outputs':outputs}


def ui(symphony_image=None):
    steps = {
        'hosting': ('Hosting', 'One Ubuntu VM with a durable managed OS disk and HTTPS ingress.'),
        'identity': ('Entra and Key Vault', 'Choose a new dedicated managed identity and vault, or reuse existing references.'),
        'workflow': ('GitHub and runtime', 'Choose a repository, branch, labels and execution limits.'),
        'images': ('Pinned images', 'Specify trusted, digest-pinned containers. No mutable latest tags.'),
    }
    built = {step: dict(name=step,label=label,subLabel=dict(preValidation=label,postValidation=label),
                       bladeTitle=label, elements=[]) for step,(label, _) in steps.items()}
    built['hosting']['elements'].append(dict(
        name='vmSize', type='Microsoft.Compute.SizeSelector', label='Virtual machine size',
        toolTip='Choose a supported size in this region. Check regional family quota before deploying.',
        osPlatform='Linux', count=1, recommendedSizes=RECOMMENDED_SIZES,
        imageReference=dict(publisher='Canonical', offer='ubuntu-24_04-lts', sku='server'),
        constraints=dict(allowedSizes=VM_SIZES)))
    built['hosting']['elements'].append(dict(name='recoveryAdminUsername', type='Microsoft.Compute.UserNameTextBox',
        label='Recovery administrator username', toolTip='Choose the Linux account that will hold the recovery SSH public key.',
        osPlatform='Linux', constraints=dict(required=True, regex=r'^.{1,32}$',
            validationMessage='Use 1 to 32 characters for the Linux recovery username.')))
    outputs = {'location': '[location()]', 'vmSize': "[steps('hosting').vmSize]",
               'recoveryAdminUsername': "[steps('hosting').recoveryAdminUsername]"}
    release_channel = "steps('images').updateChannel"
    automatic = expr(f"not(equals({release_channel}, 'manual'))")
    built['images']['elements'].extend([
        dict(name='updateChannel', type='Microsoft.Common.DropDown', label='Symphony updates',
             defaultValue='Manual', toolTip='Choose which verified GitHub releases the VM installs automatically.',
             constraints=dict(required=True, allowedValues=[dict(label='Manual', value='manual'),
                 dict(label='Latest stable release', value='latest'), dict(label='Current patch line', value='patch')])),
        dict(name='maintenanceStartUtc', type='Microsoft.Common.TextBox', label='Window start (UTC)',
             defaultValue='02:00', visible=automatic, toolTip='The daily maintenance window starts at this UTC time.',
             constraints=dict(required=automatic, regex=r'^([01][0-9]|2[0-3]):[0-5][0-9]$',
                              validationMessage='Enter a UTC time in 24-hour HH:MM format.')),
        dict(name='maintenanceDurationMinutes', type='Microsoft.Common.DropDown', label='Window length',
             defaultValue='2 hours', visible=automatic, toolTip='Defer an upgrade if workers are still busy when the window closes.',
             constraints=dict(required=automatic, allowedValues=[dict(label=f'{h} hour' if h == 1 else f'{h} hours',
                              value=str(h * 60)) for h in (1, 2, 4, 6)]))])
    outputs['updateChannel'] = expr(release_channel)
    outputs['maintenanceStartUtc'] = expr(f"if(equals({release_channel}, 'manual'), '02:00', steps('images').maintenanceStartUtc)")
    outputs['maintenanceDurationMinutes'] = expr(f"if(equals({release_channel}, 'manual'), 120, int(steps('images').maintenanceDurationMinutes))")
    id_step = built['identity']['elements']
    id_step.append(dict(name='entraSetupHelp', type='Microsoft.Common.InfoBox', options=dict(icon='Info',
        text='Use an existing single-tenant app and operator group, or first run the tenant-admin Entra setup helper. The wizard does not grant directory permissions.',
        uri='https://github.com/ReleasedGroup/Symphony/tree/main/deploy/azure-marketplace#entra-application-and-operator-group')))
    mode = "steps('identity').credentialMode"
    new = f"equals({mode}, 'provision')"
    existing = f"equals({mode}, 'existing')"
    id_step.append(dict(name='credentialMode', type='Microsoft.Common.DropDown',
        label='Managed identity and Key Vault', defaultValue='Create dedicated identity and vault',
        toolTip='Create a vault for the credentials you enter, or supply an existing identity and Key Vault secret URLs.',
        constraints=dict(required=True, allowedValues=[
            dict(label='Create dedicated identity and vault', value='provision'),
            dict(label='Use existing identity and vault references', value='existing')])))
    outputs['credentialMode'] = expr(mode)
    codex_auth = "steps('identity').codexAuthentication"
    api_key = f"equals({codex_auth}, 'apiKey')"
    id_step.append(dict(name='codexAuthentication', type='Microsoft.Common.DropDown', label='Codex authentication',
        defaultValue='OpenAI API key', toolTip='ChatGPT sign-in is completed in the Symphony dashboard after deployment.',
        constraints=dict(required=True, allowedValues=[dict(label='OpenAI API key', value='apiKey'),
            dict(label='ChatGPT subscription', value='chatgpt')])))
    outputs['codexAuthentication'] = expr(codex_auth)
    dispatch = "steps('identity').dispatchMode"
    managed = f"equals({dispatch}, 'managed')"
    provision_managed = f"and({managed}, {new})"
    id_step.append(dict(name='dispatchMode', type='Microsoft.Common.DropDown',
        label='Issue dispatch', defaultValue='Standalone',
        toolTip='Standalone starts eligible issues on the first poll. Choose managed dispatch when a controller owns this repository.',
        constraints=dict(required=True, allowedValues=[
            dict(label='Standalone', value='standalone'),
            dict(label='Managed by a signing controller', value='managed')])))
    outputs['dispatchMode'] = expr(dispatch)
    publication = "steps('identity').githubPublicationMode"
    id_step.append(dict(name='githubPublicationMode', type='Microsoft.Common.DropDown',
        label='Publish GitHub changes', defaultValue='From this VM',
        toolTip='The VM follows Worker instructions without prompting. Grant the setup token Issues, Contents and Pull requests read and write access in the selected repository.',
        constraints=dict(required=True, allowedValues=[
            dict(label='From this VM', value='vm'), dict(label='From an operator environment', value='external')])))
    outputs['githubPublicationMode'] = expr(publication)
    lease_mode = "steps('identity').leaseKeyMode"
    use_lease = f"and({managed}, or({existing}, equals({lease_mode}, 'existing')))"
    id_step.append(dict(name='leaseKeyMode', type='Microsoft.Common.DropDown',
        label='Managed lease signing key', defaultValue='Generate a new key',
        toolTip='Generate once for a new controller, or reuse a secret that this deployment identity can read.',
        visible=expr(provision_managed), constraints=dict(required=expr(provision_managed), allowedValues=[
            dict(label='Generate a new key', value='generate'),
            dict(label='Use existing Key Vault secret', value='existing')])))
    id_step.append(dict(name='leaseKeyHelp', type='Microsoft.Common.InfoBox', options=dict(icon='Info',
        text='Azure stores a generated key in Key Vault and exposes only its URI. Separately configure your signing controller to read that secret before dispatching work.'),
        visible=expr(f"and({provision_managed}, equals({lease_mode}, 'generate'))")))
    outputs['leaseKeyMode'] = expr(f"if({provision_managed}, {lease_mode}, 'existing')")
    for key, (label, tip, value, pattern, step) in SPECS.items():
        if key == 'sshPublicKey':
            name = 'recoverySsh'
            built[step]['elements'].append(dict(name=name, type='Microsoft.Compute.CredentialsCombo',
                label=dict(authenticationType='Recovery authentication', sshPublicKey=label),
                toolTip=dict(authenticationType='SSH public key only.', sshPublicKey=tip),
                constraints=dict(required=True), options=dict(hidePassword=True), osPlatform='Linux'))
            call = f"steps('{step}').{name}"
            outputs[key] = expr(f"coalesce({call}.sshPublicKey, '')")
            # An existing key selected in another resource group is passed as
            # public key text. A new key is created in this wizard's group.
            outputs['recoverySshKeyResourceId'] = expr(
                f"if({call}.generateNewSshKey, concat(subscription().id, '/resourceGroups/', "
                f"resourceGroup().name, '/providers/Microsoft.Compute/sshPublicKeys/', {call}.sshKeyName), '')")
            continue
        pattern = pattern or (IMAGE if key.endswith('Image') else SECRET)
        text = dict(name=key,type='Microsoft.Common.TextBox',label=label,toolTip=tip,
                    constraints=dict(required=True,regex=pattern,validationMessage=f'Enter a valid {label.lower()}.'))
        if key == 'workflowInstructions':
            text.update(multiLine=True, constraints=dict(required=True, regex=r'^(?=\s*\S)[\s\S]{1,}$',
                        validationMessage='Enter worker instructions containing at least one non-whitespace character.'))
        if key == 'executionLabels':
            text['constraints']['required'] = False
        if key in {'publisherSecret', 'githubWriteSecret'}:
            text['constraints']['required'] = False
            text['constraints']['regex'] = '^$|' + SECRET
        if key == 'dnsLabel':
            availability = "steps('hosting').dnsAvailability.available"
            path = ("concat(subscription().id, '/providers/Microsoft.Network/locations/', location(), "
                    f"'/CheckDnsNameAvailability?api-version={NETWORK}&domainNameLabel=', "
                    "encodeUriComponent(steps('hosting').dnsLabel))")
            built[step]['elements'].append(dict(name='dnsAvailability', type='Microsoft.Solutions.ArmApiControl',
                                               request=dict(method='GET', path=expr(path))))
            text['constraints'] = dict(required=True, validations=[
                dict(regex=pattern, message='Enter 3–63 lowercase letters, digits or hyphens. Start with a letter and end with a letter or digit.'),
                dict(isValid=expr(f"equals({availability}, true)"),
                     message=expr(f"if(equals({availability}, false), 'This DNS label is taken in the selected region.', "
                                  "'Azure could not confirm DNS availability. Check access and retry.')"))])
        if key == 'symphonyImage' and symphony_image:
            value = symphony_image
        if value is not None:
            text['defaultValue'] = value
        built[step]['elements'].append(text)
        call = f"steps('{step}').{key}"
        outputs[key] = expr(f'int({call})' if key in INTEGERS else call)
        if key == 'publisherSecret':
            text['visible'] = expr(api_key)
            outputs[key] = expr(f"if({api_key}, {call}, '')")
        if key == 'githubWriteSecret':
            on_vm = f"equals({publication}, 'vm')"
            text['visible'] = expr(on_vm)
            outputs[key] = expr(f"if({on_vm}, {call}, '')")
        if key == 'identityResourceId' or key in SECRET_INPUTS:
            show = use_lease if key == 'leaseSecret' else f'and({existing}, {api_key})' if key == 'codexSecret' else existing
            text['visible'] = expr(show)
            text['constraints']['required'] = expr(show)
            outputs[key] = expr(f"if({show}, {call}, '')")
    for key, (value, _, label) in SECRET_INPUTS.items():
        if key == 'leaseSecret':
            # The legacy supplied key is an optional ARM-only input. The portal generates or references one.
            continue
        show = f'and({new}, {api_key})' if key == 'codexSecret' else new
        id_step.append(dict(name=value, type='Microsoft.Common.PasswordBox',
            label=dict(password=label, confirmPassword=f'Confirm {label}'),
            toolTip='Enter a credential issued for this deployment. Azure stores it in the dedicated vault.',
            constraints=dict(required=expr(show), regex=r'^[A-Za-z0-9._~+/=:-]{12,}$',
                             validationMessage=f'Enter the issued {label.lower()} with at least 12 characters.'),
            visible=expr(show)))
        outputs[value] = expr(f"if({show}, steps('identity').{value}, '')")
    return {'$schema':'https://schema.management.azure.com/schemas/0.1.2-preview/CreateUIDefinition.MultiVm.json#',
            'handler':'Microsoft.Azure.CreateUIDef','version':'0.1.2-preview',
            'parameters':dict(config=dict(isWizard=True,basics=dict(description='Deploy a single-tenant Symphony instance for one GitHub repository.')),
                              basics=[],steps=list(built.values()),outputs=outputs)}


def plan_tracking_id(value):
    if not re.fullmatch(r'pid-[A-Za-z0-9_.-]+', value) or len(value) > 64:
        raise ValueError("Copy the literal pid- tracking ID from the plan's Technical configuration page.")
    return value


def files(symphony_image=None, *, tracking_id):
    if symphony_image is not None and not re.fullmatch(IMAGE, symphony_image):
        raise ValueError('Symphony image must be specified as registry/repository@sha256:<64 hex characters>.')
    template = main_template(symphony_image)
    template['resources'].append({
        'type': 'Microsoft.Resources/deployments', 'apiVersion': '2020-06-01',
        'name': plan_tracking_id(tracking_id),
        'properties': {'mode': 'Incremental', 'template': {
            '$schema': 'https://schema.management.azure.com/schemas/2015-01-01/deploymentTemplate.json#',
            'contentVersion': '1.0.0.0', 'resources': []}}})
    return {name: (json.dumps(data,ensure_ascii=True,indent=2)+'\n').encode('utf-8') for name,data in
            [('mainTemplate.json', template), ('createUiDefinition.json', ui(symphony_image))]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--out', type=Path)
    action.add_argument('--check-tracking-id', action='store_true')
    parser.add_argument('--tracking-id', required=True, help="Literal tracking ID from this Marketplace plan.")
    parser.add_argument('--symphony-image', help='Verified release image reference, including @sha256 digest.')
    args = parser.parse_args()
    try:
        plan_tracking_id(args.tracking_id)
        if args.check_tracking_id:
            return
        payloads = files(args.symphony_image, tracking_id=args.tracking_id)
    except ValueError as error:
        parser.error(str(error))
    args.out.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(args.out/'symphony-marketplace.zip','w',compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in payloads.items():
            (args.out/name).write_bytes(payload)
            entry = zipfile.ZipInfo(name,date_time=(2020,1,1,0,0,0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry,payload)


if __name__ == '__main__':
    main()
