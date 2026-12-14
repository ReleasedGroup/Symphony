# Symphony for Azure Marketplace

This directory generates an Azure Application **solution template** for a single repository per isolated instance. Marketplace installs the Azure infrastructure and starts Symphony without an interactive shell. The existing dashboard and API sit behind TLS and the customer's single-tenant Entra sign-in. In the default **Standalone** mode, Symphony polls GitHub on startup and can claim an eligible open issue on the first poll. Choose **Managed by a signing controller** when a backplane coordinates dispatch across installations.

[Marketplace listing copy, logos and certification notes](listing/README.md)

## What the template creates

A standard public IP with a predictable Azure DNS name, a dedicated network and security group, and one Ubuntu VM with a managed OS disk. Only ports 80 (certificate issuance and redirect) and 443 (HTTPS) are reachable externally. No SSH, orchestration port, Docker socket or authentication service port is published. The VM runs Caddy, OAuth2 Proxy and the existing Symphony container. OAuth2 Proxy gates both browser sessions and signed Entra bearer tokens. The operator group is checked for both. The wizard can create a dedicated user-assigned managed identity and vault or use existing references. In both cases the VM receives only secret URIs. It never receives Graph directory permissions.

SQLite and Git worktrees stay on local managed-disk-backed storage, not an Azure Files network share. The plan intentionally avoids autoscaling. Deploy a new isolated instance with distinct credentials and state for each repository. The OS disk is detached on VM deletion; arrange backups and disk cleanup as part of your retention policy. A VM, managed disk and public IP incur Azure charges.

The single VM is the execution and recovery unit for one repository. Git worktrees, SQLite and disposable build volumes use the VM’s managed disk. Caddy provides public TLS and OAuth2 Proxy enforces Entra operator access. File operations and repository checks start short-lived local workers. On-demand host services handle GitHub reads and writes using the repository PAT supplied during setup. A VM outage pauses work on that repository until the instance and its disk recover.

Azure Managed Run Command installs Docker, pulls the selected Symphony digest and copies the host installer and helpers from that image. It checks each host file against the SHA-256 manifest in the Marketplace ZIP before executing the installer. The same release supplies the engine, MCP tools and host services. The Azure template provisions one compute host for all of these services.

```mermaid
flowchart LR
    Operator -->|HTTPS| Caddy
    subgraph VM["One Ubuntu VM per repository"]
        Startup["Host startup"] --> Symphony
        Caddy --> Auth["OAuth2 Proxy"] --> Symphony --> Codex["Codex app-server"]
        Symphony --> Disk[("SQLite and Git worktrees")]
        Codex --> Workers["Isolated file and build workers"] --> Disk
        Codex --> Reads["Repository and web reads"]
        Codex --> Publisher["GitHub actions and receipts"]
    end
    Startup -->|managed identity| Vault["Azure Key Vault"]
    Auth --> Entra["Microsoft Entra ID"]
    Codex --> OpenAI["OpenAI API"]
    Reads --> GitHub
    Reads --> Web["Approved web hosts"]
    Publisher --> GitHub
```

## Before installing

1. Choose an Azure public-cloud region and a globally available DNS label within that region. The deployment will use `https://<label>.<region>.cloudapp.azure.com/`. Use a new resource group and substitute the actual region programmatic name (for example `australiaeast`).
2. In that tenant, [register a single-tenant web app](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app). Register the exact HTTPS **Web** callback `https://<label>.<region>.cloudapp.azure.com/oauth2/callback`. No wildcard, common tenant, public client flow or delegated Microsoft Graph mail/file access is needed for the web app.
3. Create a small security group of **trusted Symphony operators**, assign it to the Enterprise Application and set **Assignment required**. Configure the app to [emit group object IDs in both ID and access tokens](https://learn.microsoft.com/en-us/entra/identity/hybrid/connect/how-to-connect-fed-group-claims). Prefer groups assigned to the application (`ApplicationGroup`); put operators directly in the group. If Entra omits that group claim, the gateway refuses access rather than querying Graph or falling back to broad tenant access. The group object ID is a required deployment input. All group members can use the operator APIs; this is not a separate viewer/admin RBAC system.
4. If using the API from a client, expose a delegated scope on the Symphony registration and configure an approved client to request it, following [Microsoft’s API registration guide](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-configure-app-expose-web-apis). Set the resource's requested access-token version to 2. The gateway checks issuer, audience, expiry, signature and operator group membership; it does not implement separate permission per OAuth scope. Do not enable an app-only client-credentials path for this plan. Use the existing browser session for the same-origin dashboard APIs.
5. Choose one credential mode in **Entra and Key Vault**:
   - **Create dedicated identity and vault** creates a user-assigned managed identity, an RBAC-enabled Key Vault and the configured provider secrets. The VM identity receives **Key Vault Secrets User** at the vault and **Key Vault Secrets Officer** on each installed provider secret so operators can rotate it from the dashboard. Azure requires permission to deploy these resources and assign roles. Enter provider-issued values in the masked fields; they are ARM `secureString` inputs to the secret resources, not VM configuration or deployment outputs. Do not enable ARM request/response debugging. Use a fresh resource group; redeploying this mode can create new secret versions. The vault has soft delete and purge protection.
   - **Use existing identity and vault references** accepts the identity resource ID and three provider secret URIs. Grant the identity read access to the selected secrets. The deploying principal needs permission to attach it, and the VM must reach the vault's data endpoint. This is the default for direct ARM callers omitting `credentialMode`.
   - Both credential modes support the following providers.
   - One fine-grained GitHub PAT scoped to the configured repository. Grant **Issues**, **Contents** and **Pull requests** read and write access for unattended issue edits, branch creation, PRs and merges. For external publication, the setup PAT needs read access to those resources. [Create a fine-grained GitHub token](https://github.com/settings/personal-access-tokens/new)
   - For **Codex authentication**, choose **OpenAI API key** to supply a project key, or **ChatGPT subscription** to connect your account after deployment. The subscription option starts the dashboard immediately and holds new issue dispatch until sign-in. The optional README draft-publisher profile requires an API key. [OpenAI Platform project keys](https://platform.openai.com/api-keys)
   - The Entra web application client secret.
   - For **Issue dispatch**, leave **Standalone** selected to run on this VM. **Managed by a signing controller** additionally requires a dedicated signing key shared with that controller. The wizard can generate a key in a new vault or accept an existing secret URI.
6. The wizard pre-fills the official, digest-pinned Linux/amd64 Caddy 2 and OAuth2 Proxy v7.15.6 images. The release ZIP also pre-fills the exact Symphony image published by CD to GHCR. A ZIP built locally or in PR CI does not guess a Symphony digest; supply your reviewed image reference or build the ZIP with `--symphony-image ghcr.io/owner/repository@sha256:<digest>`. All three fields are editable and require digest references. This template does not log in to private registries.

## Release image and Marketplace ZIP

Publishing a GitHub release runs Linux and Windows validation, builds the Linux/amd64 Symphony image with Git, GitHub CLI (`gh`), Node.js, npm and the pinned Codex CLI, smoke-tests it as the unprivileged container user without network access, then pushes it to `ghcr.io/releasedgroup/symphony-marketplace:<release-tag>`. The generated Marketplace ZIP defaults to the exact pushed digest only after the registry accepts an anonymous read and the same image passes its smoke test. The release carries the ZIP, its checksum, and `symphony-container-image.txt` containing the pinned reference.

Before the first release, check the organization’s package inventory for a name collision. After the first upload, verify the dedicated package’s owner, source repository, revision and complete version history against the approved release. Review the image contents for secrets before making only the dedicated Marketplace package public. Use the release job’s built-in token with package write access, scoped to the Symphony repository. Keep the existing private Symphony package and organization policies unchanged. If the anonymous check stopped the first run, compare the package digest to the successful publish job summary, then rerun only the failed jobs on the same tag. The verification job pulls the recorded digest and passes it to the ZIP builder. A push to a branch or PR builds and smoke-tests the image on CI but does not push it to a registry. This workflow does not update or publish the Marketplace listing.

## Automatic updates from GitHub Releases

Choose **Latest stable release** during Marketplace setup to have the VM install the official Symphony image whenever a newer stable GitHub release is promoted. The VM updates in place. Publishing a new Marketplace listing governs new deployments. Existing VMs follow their own update policy.

| Channel | What the VM does |
| --- | --- |
| Manual (default) | Shows available releases and leaves installation to the operator. |
| Latest stable release | Follows the stable release marked latest on GitHub, including new major and minor versions. |
| Current patch line | Installs the highest published stable patch in the installed major and minor line. For example, an instance on v1.2.3 can move to v1.2.10 while v1.3.0 is available. |

On updater-enabled installations, open **Instance → Updates** to change the channel or the daily UTC maintenance window. The default window starts at 02:00 UTC and lasts two hours. Windows can cross midnight. The status panel shows the window in your local time, the installed and available versions, drain progress, the last check and the result of the last upgrade. Choosing **Manual** during a drain cancels the pending switch and restores dispatch.

### Enroll an existing Marketplace VM

Install the updater once from an updater-enabled stable release with a version equal to or newer than the VM. On a workstation with GitHub CLI and Sigstore Cosign, download the enrollment script and verify its tagged workflow signature. This example selects GitHub’s latest stable release.

```bash
repo=ReleasedGroup/Symphony
tag=$(gh api "repos/$repo/releases/latest" --jq .tag_name)
gh release download "$tag" --repo "$repo" \
  -p symphony-enroll-updates.sh -p symphony-enroll-updates.sh.sha256 -p symphony-enroll-updates.sigstore.json
sha256sum -c symphony-enroll-updates.sh.sha256
cosign verify-blob --bundle symphony-enroll-updates.sigstore.json \
  --certificate-identity "https://github.com/$repo/.github/workflows/release-packages.yml@refs/tags/$tag" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com symphony-enroll-updates.sh
```

Copy the verified script to the VM and run `sudo bash symphony-enroll-updates.sh latest 02:00 120`. Alternatively, the VM owner can submit it through Azure Run Command from the workstation.

```bash
{ echo "bash -s -- latest 02:00 120 <<'SYMPHONY_ENROLL'"; cat symphony-enroll-updates.sh; echo SYMPHONY_ENROLL; } > enroll-vm.sh
az vm run-command invoke --resource-group "$RESOURCE_GROUP" --name "$VM_NAME" \
  --command-id RunShellScript --scripts @enroll-vm.sh
```

Use `patch` to follow the installed version line. Supported window lengths are 60, 120, 240 and 360 minutes. Enrollment installs a local systemd timer while the current engine continues running. An older engine gains **Instance → Updates** when it first upgrades. Until then, rerun the verified enrollment script to change its policy, or inspect `systemctl status symphony-updates.timer` and `journalctl -u symphony-updates.service`.

### What happens during an upgrade

The VM checks the public GitHub release feed hourly and retries an incomplete promotion after ten minutes. During the selected window, it pulls the exact GHCR image digest from the signed release manifest. It verifies the image version, source commit and packaged host files before pausing dispatch. Existing workers and cleanup continue to completion. If the window ends before they finish, the VM defers the upgrade and restores the previous dispatch state. Queued retries keep their place.

The host stops the drained engine, takes a private snapshot of SQLite, the workflow, application settings, Codex configuration and host service files, then starts the replacement. It checks the health endpoint, running image digest, reported release tag and persisted pause before dispatch can resume. Worktrees and Codex sign-in data stay on their existing volumes. An instance that was already paused stays paused. Managed instances still require a valid managed lease to resume.

If installation or health verification fails, the timer restores the previous service files, image and database before restoring dispatch. It holds the failed version until a newer eligible release arrives. A durable transaction on the VM lets the timer continue recovery after a reboot. Recovery failures are visible in **Instance → Updates** and the systemd journal.

Updates use public GitHub API and release asset endpoints, GHCR and Sigstore’s public trust services over HTTPS. The customer’s tracker PAT and Azure credentials stay out of release discovery and verification. The public feed supports the official x64 Marketplace image and recognizes stable tags such as `v1.2.3`, `V1.2.3` and `1.2.3`. Signature verification uses the exact published spelling.

### Promote a release

The tagged release workflow verifies the anonymously pullable GHCR digest and Marketplace ZIP, rehearses a real engine upgrade and rollback from a previous stable image, and signs the manifest and enrollment script with GitHub Actions OIDC. It uploads the signature bundle before the manifest. The VM verifies the workflow identity for the exact release tag. Drafts, prereleases, downgrades and unpromoted images are ineligible.

To recover an interrupted promotion, run `gh workflow run release-packages.yml --repo ReleasedGroup/Symphony --ref "$tag" -f release_tag="$tag"`. Publish a new tag to change an already promoted image.

## Rotate provider credentials

Sign in to **Instance → Credentials** and choose **Rotate** beside the GitHub token, OpenAI API key or Microsoft Entra client secret. Each row shows the Key Vault secret name and the version currently loaded by this VM.

1. Obtain a replacement from the provider. Give the GitHub PAT the repository access configured at setup. Use an OpenAI project key with access to the selected model. For Entra, add a client secret to the existing app registration and copy its **Value**. Keep the previous credential valid through activation. [GitHub personal access tokens](https://github.com/settings/personal-access-tokens) · [OpenAI project keys](https://platform.openai.com/api-keys) · [Entra app registrations](https://entra.microsoft.com/)
2. Choose **New credential value** and paste it into the masked field, or choose **Existing Key Vault version** and enter a 32-character version ID. Leave the version blank to activate the vault’s latest version. **Verify and rotate** checks the replacement with the provider.
3. Follow **Latest rotation**. Symphony pauses new dispatch, lets active workers and cleanup finish, then restarts with the verified version. The dashboard may briefly reconnect. If health checks fail, Symphony restores the exact previous version. Dispatch returns to its prior state.
4. Wait for **Active**. Confirm the operation that uses this credential, such as operator sign-in in a fresh browser session for Entra. You can then retire the previous credential at its provider.

An existing identity with read access can activate a version already in the vault. Instances upgraded from a release that granted only read access can use this option immediately. To paste replacements into the dashboard for a customer-managed vault, grant the VM identity permission to set versions on the specific provider secret. For an Azure RBAC vault, run the following command for each credential you intend to rotate this way.

```bash
az role assignment create \
  --assignee-object-id "<vm-identity-principal-id>" \
  --assignee-principal-type ServicePrincipal \
  --role "Key Vault Secrets Officer" \
  --scope "<vault-resource-id>/secrets/<provider-secret-name>"
```

The instance pins an activated version across restarts. Other consumers of a shared versionless vault reference may pick up a newly stored version on their next read. GitHub tracking and publication use the rotated setup PAT by default. An independently configured publisher token keeps its own reference. ChatGPT-only installations manage their subscription under **Codex settings → Codex account**.

## Issue dispatch

| Mode | First poll | Azure credentials |
| --- | --- | --- |
| **Standalone** (default) | Claims open issues matching every configured execution label, subject to capacity, dependencies and pause state. | GitHub, OpenAI and Entra credentials. |
| **Managed by a signing controller** | Waits for the first valid signed renewal from the controller after every engine start. | The three provider credentials plus the controller's signing key. |

Use one active standalone installation per repository and execution scope. The VM coordinates its workers through SQLite dispatch claims and heartbeats. An independent installation using another disk has its own claims. The operator can pause, drain or resume the instance through the authenticated management API. With VM publication, Codex follows the Worker instructions and receives a receipt for each GitHub action.

Direct ARM deployments default to `dispatchMode=standalone`. For an existing signing controller, pass `dispatchMode=managed` explicitly. In standalone mode Azure skips the signing secret, key-generation script, key-writer identity and its role assignment. The deployment outputs a generated signing-key URI only when managed dispatch requests a generated key.

### Managed lease signing key

- **Generate a new key** (default when creating a dedicated identity and vault): Azure runs a deployment script that generates 32 cryptographically random bytes, encodes them as 64 hexadecimal characters and writes them directly to the generated-lease-signing-key secret in the application Key Vault. The form does not collect the value, and the deployment exposes only the `generatedLeaseSecretUri` output. No key value is printed. The separate script identity can manage only that one secret; the VM identity only reads. This route also needs Azure Deployment Scripts (Azure Container Instances and temporary storage), permission to create their support resources, and connectivity to Key Vault.
- **Use existing Key Vault secret:** enter the HTTPS secret URI; the VM identity must already have permission to read that specific secret. For a controller already signing leases, prefer the wizard's **Use existing identity and vault references** option with a preauthorised identity. If using a newly created VM identity with an external secret, separately grant it permission before bootstrap can succeed. This choice never writes to the existing lease vault. For direct ARM callers using the legacy `leaseSigningKey` secure parameter, keep the default `leaseKeyMode=supplied`.
- **Connect your signing controller:** configure the independently authorised controller to read the same secret before dispatching work (scope its read access to that lease secret). This wizard does not install or authorise the controller and never bypasses lease validation. For new installs, ARM grants the generator access to the named secret. The generator creates its first version after Key Vault confirms that the secret is missing. Repeat runs reuse the existing key, and an interrupted older install can finish from its pending marker. This package is not a migration for an existing two-vault installation; keep its original secret URI. The secret is preserved on repeat deployments; do not run concurrent initial deployments into the same resource group or use complete-mode deployments to switch an existing instance between credential modes.

### Switch a running preview to standalone

Marketplace install records from v0.1.23 use managed dispatch. Restarting that release or replaying its installer preserves that choice. The host migration below works with the original v0.1.23 launcher or a managed installation whose launcher matches this checkout. The v0.1.23 migration pairs the new launcher with its matching digest-pinned engine. It saves the old launcher, GitHub publisher, workspace broker, image reference and installation record for rollback. The instance generation, workflow, Codex configuration, SQLite database and Git worktrees stay on the VM.

1. Review the open issues carrying every execution label. Stop renewals from any controller and retire any other dispatcher for this execution scope. A standalone instance can claim eligible work as soon as you resume it.
2. Call `POST /api/v1/management/drain?timeout_ms=30000` through the operator gateway. Wait for HTTP 200 and `quiescent=true`. Back up the disk using your normal recovery procedure.
3. Place `migrate-standalone.sh`, `bootstrap.sh`, `github_publication.py`, `workspace_context.py`, `git_reconciliation.py`, `workspace_policy.py`, `workspace-checks.sh` and `workspace_broker.py` from the same release checkout in a root-owned directory on the VM. Set `SYMPHONY_RELEASE_IMAGE` to its full image reference from `symphony-container-image.txt`. Preload private preview images using an identity with pull access to that registry. Run the following from the reviewed directory.

```sh
sudo systemctl stop symphony-marketplace.service
sudo bash ./migrate-standalone.sh apply "$SYMPHONY_RELEASE_IMAGE"
sudo systemctl start symphony-marketplace.service
```

4. Check that the service is active and the management status still reports `paused=true` and `dispatchDeniedReason=null`. Call `POST /api/v1/management/resume` to start polling immediately. The journal, management status and dashboard’s **Instance** view show the selected dispatch mode. VM publication uses the setup PAT unless a writer override is configured. Startup updates the previous bundled Codex publication instructions. Operator-written instructions retain their wording.

To return to managed dispatch, drain and stop the service, run `sudo bash ./migrate-standalone.sh rollback`, then start the service. The saved record, publisher, GitHub context helper and launcher live in the root-only `/etc/symphony-marketplace/dispatch-before-standalone` directory. The helper verifies that the engine has stopped and resets systemd’s start counter after each successful change. It can restore a stopped instance that hit its start limit. A managed restart requires a fresh valid renewal before resuming. Keep the original signing secret available for rollback.

## Entra application and operator group

**Reuse an application:** enter its Application (client) ID and the operator group's Object ID, not the app object ID or the group's name. Configure the exact Web callback, single-tenant sign-in, application group claims and required assignment as described above. Supply the client secret in the masked field or enter its vault URI, depending on credential mode. The wizard does not modify an existing application.

**Create an application:** the tenant admin can use the repo's Python 3 helper from an interactive Azure CLI login in the target tenant. It creates a single-tenant application and enterprise application, requires operator-group assignment, and generates a 90-day app secret via Microsoft Graph directly into an existing Key Vault. Pass an existing security group via `--group`, or one or more direct user object IDs with repeatable `--operator` to create a new group. The helper prints IDs, expiry and the public vault reference, never credentials. Use the printed values in **Use existing identity and vault references**. The helper is in the repository, not the Marketplace ZIP. It does not configure a separate client/API scope or grant runtime Graph permissions.

```sh
python3 deploy/azure-marketplace/entra_setup.py --create-new-app \
  --tenant <tenant-guid> --dns-label <wizard-dns-label> --region <azure-region> \
  --vault <existing-vault-name> --secret-name <new-dedicated-secret-name> \
  --group <operator-group-object-id>
```

Use an Azure CLI user with delegated app registration, group and enterprise app assignment permissions in that tenant and vault secret metadata/write access. For example, Graph delegated permissions depend on the action: application write, group read or write, and app-role assignment. Tenant policy or the CLI's consent grants may require an administrator to use the Entra portal instead. This helper does not grant its own permissions. Inspect the emitted object IDs before retrying a partial run; do not blindly rerun it. Schedule rotation before the 90-day expiry. To use **Create dedicated identity and vault**, create the Entra application and secret in the Entra portal first (or use an existing app) and enter the credential in the masked field. The standard Marketplace wizard does not run administrator Graph operations.

## Codex CLI configuration and authentication

The release image pins Codex CLI. With API-key authentication, the protected model process uses the Responses API and reads its model key directly. To use a personal subscription, open **Codex settings → Connect ChatGPT**, request a code, then enter it on OpenAI’s device sign-in page. Codex keeps the credentials in a separate private profile on the persistent Codex volume. An operator can disconnect the account and restore the instance’s configured provider. [Sign-in instructions](../../docs/UserGuide.md#connect-a-chatgpt-subscription) The operator-installed base configuration at `/home/symphony/.codex/config.toml` sets workspace-write, turns off shell networking and registers the Symphony workspace MCP. The Marketplace launcher removes the tracker token, lease key and Git askpass from the Codex process environment.

**Issue files and checks.** Codex uses `symphony_workspace` to list, read, create, edit and remove worktree files. The host broker starts an unprivileged container with only the assigned worktree mounted. Each worker has a read-only root, a private temporary directory, dropped capabilities and no network. File edits verify the last-read revision and replace the file atomically. The tools reject symlinks, hardlinks, traversal and protected Git and Codex metadata. Regular files can contain up to 8 MiB. `read_file` returns a SHA-256 `revision`. Large files and explicit page requests also return the byte `size` and `nextOffset`. Continue with `offset` and `expectedRevision`. Each UTF-8 or base64 page contains up to 256 KiB of source bytes. `write_file` replaces a file or, when given `offset` and `deleteBytes`, edits a byte range at the expected revision. The image read mode displays PNG, JPEG, GIF and WebP files up to 256 KiB.

Use `run_check` with `{"check":"git_diff_check"}` to run Git’s whitespace and conflict-marker check on unstaged changes to tracked files in the assigned worktree. The check uses the worktree’s index and Git objects read-only. After publication, `github_pr_diff_check` checks the complete PR, including newly committed files, and returns its base, head, merge base, exit code and bounded diagnostics.

The `run_check` tool also supports .NET build and test, Playwright, Node’s test runner, npm test and Python unittest. The Symphony image includes the full .NET 10 SDK. For `dotnet_test` or `dotnet_build`, set the optional `target` to a relative project or solution path. A single root solution is selected automatically, followed by a single root project. The tool reports the phase, exit code and up to 32 KiB of output, preserving the end of long build and test logs.

For browser verification, select `playwright_test`. It runs the root Playwright Test configuration by default. Use `target` for a nested `playwright.config.*` or a Node `.test.cjs`, `.test.mjs` or `.test.js` suite. The image includes a matching Playwright library and Chromium, Firefox and WebKit engines. The Marketplace x64 image also includes stable Google Chrome (`chrome`) and Microsoft Edge (`msedge`). Mobile profiles emulate Android and iPhone. Report WebKit and emulation under the names of the engines and profiles actually exercised.

When the suite needs dependencies, set `npmProject` to the directory containing `package-lock.json` (use `.` for the root) and/or `dotnetTarget` to its project or solution. The restore phase uses fixed TLS relays to the public registries and installs npm dependencies with lifecycle scripts disabled. Start the application on loopback from the suite or its Playwright `webServer` configuration. Build steps and browser tests run in the same private copy with the registry sockets removed. For example, `{"check":"playwright_test","target":"tests/browser/core.test.cjs","npmProject":"ui","dotnetTarget":"App.sln"}` prepares a .NET application and a locked UI package before running its Node suite. The tool returns the suite’s output and exit code within the same 15-minute budget as a .NET check.

Each .NET check copies its assigned worktree to a private disk volume and starts with an empty NuGet cache. During restore, a socket on the same VM forwards TLS connections to `api.nuget.org:443`. The .NET CLI verifies TLS and uses the repository’s NuGet configuration. The worker then runs `dotnet build` or `dotnet test` in Release with `--no-restore`, using the restored packages. This phase has only loopback networking. The worker removes the volume on completion or cancellation. Restore and execution share a 15-minute deadline. A failed restore returns its NuGet diagnostics immediately. Node, npm and Python checks continue to run offline on disposable source copies.

The deployment preflight calls the installed Codex app-server to write and read a file and reject a sibling path and Git metadata. This works on the Ubuntu Marketplace VM where Docker denies the namespace required by Codex's built-in shell sandbox.

**GitHub and web.** Symphony uses the repository-scoped tracker token for polling and cloning. The context service sends it to the GitHub API to read issues, pull requests and paginated reviews and comments for Codex. Codex can fetch HTTPS text pages and small images from approved public hosts and use provider-backed live web search. File and test workers run without deployment credentials.

### Development environments

Open **Environments → Add image**. Choose Web tools, Python, Node.js, Go or Custom image. Give the environment a display name, enter its tagged image or SHA-256 digest, and add each check with a name, command and repository-relative working directory. A dot selects the repository root. Choose **Use as the default image** if workers should use this environment when they omit the image ID. Add another image for a service that needs a different toolchain. Saved settings apply to the next check.

For example, create an image named **Python** with `python:3.13-slim`. Add **Unit tests** with directory `services/api` and command `python -m unittest discover -v`. A worker discovers the saved ID in `list_tool_catalog` and calls `run_check` with `{"check":"environment_check","environment":"python","task":"Unit tests"}`. The broker runs the configured executable and arguments directly. For multi-step work, register a project script such as `./scripts/check.sh` as the command.

Use Linux/amd64 images that run as a numeric, non-root user and contain the tools and dependencies your check needs. For a private registry, have the VM administrator run `sudo docker --config /etc/symphony-marketplace/registry login registry.example` with a pull-only credential for the image. Substitute the registry’s hostname. Verify access with `sudo docker --config /etc/symphony-marketplace/registry pull registry.example/team/toolchain:1.0`. The broker reads that root-owned directory when pulling an image. Check containers receive a disposable writable copy, a private home and loopback networking. The broker resolves tags at each check and runs the resolved image ID. A digest selects an exact build and can use the local cache.

**Web tools** selects a release-matched image containing PHP, Composer, Node.js, Python and PyYAML. It includes the checks below without extra setup. The standard Symphony .NET SDK and Playwright checks remain available on installations with an empty image catalog.

| Check | Example arguments to `run_check` |
| --- | --- |
| Run a package script | `{"check":"npm_script","environment":"web-tools","workingDirectory":"frontend","script":"test"}` |
| Lint PHP source | `{"check":"php_lint","environment":"web-tools","target":"src"}` |
| Run a PHP entry point | `{"check":"php_test","environment":"web-tools","target":"tests/smoke.php"}` |
| Discover Python tests | `{"check":"python_tests","environment":"web-tools","target":"tests","pattern":"test_*.py"}` |
| Validate Composer files | `{"check":"composer_validate","environment":"web-tools","workingDirectory":"backend"}` |
| Update an npm lockfile | `{"check":"npm_lock","environment":"web-tools","workingDirectory":"frontend","expectedRevision":null}` |

Use the ID from your catalog if you renamed the environment when adding it. npm restore uses the fixed public registry relay with lifecycle scripts disabled. The broker runs the selected script offline. For an existing lockfile supply its current SHA-256 revision. The trusted importer rechecks the manifest and original lock, saves the generated lock and returns its revision. Publish it with `{"path":"frontend/package-lock.json","worktreeSha256":"<returned revision>"}` in `github_propose`.

### Codex Cloud

1. Connect a ChatGPT account in **Codex settings**. In Codex, connect the GitHub repository, configure its setup and publish the cloud environment. [OpenAI cloud setup guide](https://help.openai.com/en/articles/20001545-using-codex-cloud)
2. Open **Environments → Connect environment**. Enter a display name, the published environment ID or its unique name, and a branch that exists on the connected remote. Prefer the ID if names can change.
3. Choose **View tasks** to see recent work, send instructions and open the result in Codex. Cloud tasks use the connected account's allowance and start with the selected remote branch. Commit any required local edits to that branch before delegating them.
4. To permit unattended delegation, edit the connection and select **Allow issue workers to submit tasks**. Through `codex_cloud_task`, a worker submits a prompt and a stable request key and reads the status or diff of its own task. Repeating a submission with the same instructions and key returns its existing receipt. If the service loses the response, check recent tasks before creating another request.

Symphony uses a separately pinned Codex 0.172.0 executable for the existing hosted-task submit, list, status and diff commands. The main runtime and model picker use the newer Codex pinned by the image. The Cloud adapter has its own executable path and retains the existing account and workspace restrictions. OpenAI manages the hosted image, setup, secrets and environment lifecycle. The Azure worker continues to own the issue worktree and GitHub publication. [Codex CLI reference](https://developers.openai.com/codex/cli/reference/)

### Publishing GitHub changes

**From this VM** uses the setup GitHub PAT for issue edits, branches, PRs and merges specified by the Worker instructions. Leave **Override the GitHub publication token** blank. To use a dedicated writer identity, enter its Key Vault secret URI in the override field. The publisher receives the token through a private systemd credential. Codex reads repository context through the workspace MCP and receives publication receipts. The raw `github_graphql` tool is disabled for Marketplace agent sessions.

For large files, a `files` entry can name its `path` and `worktreeSha256`. The publisher verifies and snapshots the bytes from the assigned issue before any GitHub write. The PR contains the complete Git blob. Each reference supports 8 MiB, with 16 MiB total per proposal. Retrying the same request key uses the captured bytes. In external mode, the VM’s operator review and claim include the verified file contents alongside the compact manifest.

GitHub Actions workflows are protected by default. To allow this instance to publish a specific workflow, open **Configuration → tool-catalog.json → Trusted workflows**, enter its full repository path, choose **Apply to draft**, then **Save changes**. Each entry must name a single `.yml` or `.yaml` file directly under `.github/workflows/`. For example, the catalog can contain `"trustedWorkflowPaths": [".github/workflows/cd-release.yml"]`. Omitting the property or saving an empty list protects every workflow. The VM uses the saved list on its next publisher request, including when it executes previously queued work.

Grant the setup GitHub credential permission to write workflows in this repository. A fine-grained PAT or GitHub App needs **Workflows**, **Contents** and **Pull requests** with write access for workflow PRs. A classic PAT needs the `workflow` scope in addition to its repository access. When GitHub reports that this scope is missing, the publisher stops before creating Git objects or updating a ref. Enable the scope on the same PAT and retry. A trusted path permits workers to create, edit or delete that workflow and merge it through their assigned PR. Choose files whose automation the worker may change. GitHub still evaluates checks and repository rules.

Codex reads the base SHA using `github_base_branch` and uses `github_publication_actions` to discover action fields. It can create an issue and edit, comment on or close its assigned issue. It can also create an issue branch, publish a ready PR with UTF-8 file changes, update the PR's files or description, comment and merge. Edits and conflict resolutions apply to the assigned issue's Symphony branches in the installed repository. A merge checks the reviewed head SHA, the configured base and GitHub's mergeability. When the publisher reports `checks_unavailable`, `github_resume_work` rechecks GitHub for that PR using the recorded head and base. Branch rules still apply. Each proposal expires in two hours.

For draft-only assignments, set `draft` to `true` in the `publish_pull_request` details. To convert an existing assigned PR, submit `convert_pull_request_to_draft` with its `number`, `headSha` and `expectedUpdatedAt` set to the `updated_at` returned by `github_pull_request`. The receipt confirms the draft state on that head. A later maintainer change to the review state takes precedence.

**Dependabot maintenance.** A maintainer with write access can request `Merge Dependabot PR #123`, list several targets with `Resolve and merge #123, #456 and #789`, or request `Resolve and merge all dependency PRs`. Put the instruction in the issue title or use it as the standalone issue description. If both fields contain merge instructions, the worker can merge the Dependabot PRs covered by both. The worker uses `github_dependency_pull_requests` to list open Dependabot PRs for the configured repository and base. It follows `nextCursor` through every page, reads the current head and base with `github_pr_source`, then submits each assigned merge through the existing publisher. The setup PAT is sufficient when it can merge in that repository.

For each dependency merge, the publisher verifies the open assignment, its author's current repository permission, GitHub's Dependabot identity, the head and base repositories, both observed revisions, successful head checks, the review decision and every review-thread page. Workflow-file grants and repository rules also apply. A pending merge can be resumed with `github_resume_work` and its PR number. After a merge, read the new base before submitting the next PR. Edits, conflict commits and terminal cleanup use Symphony-owned branches. Workers cannot create or expand their own dependency-merge assignment.

With **From this VM**, Codex submits the exact action through `github_propose` with a request key and receives the GitHub receipt in that call. The host pins the repository’s immutable identity, checks the assigned issue, verifies any expected revisions and performs the action with the setup PAT. Codex can retry a read or an unmet precondition using the same request key. Concurrent submissions with that key share one claim. A completed submission returns the saved receipt. If a write loses its response, the journal records the uncertain outcome and prevents a duplicate write.

At the start of each issue attempt, `github_resume_work` returns the PR numbers published by earlier attempts. A second publication for the same issue is blocked while its PR is open or its first publication is in progress. `github_issue` also lists PRs linked through GitHub closing references. `github_pull_request` reports the observed head, aggregate CI result, merge state, review decision and unresolved thread counts. A missing check result means verification is unavailable.

The worker runs unattended with Codex `approval_policy = "never"`. The launcher sets `default_tools_approval_mode = "approve"` for the installed workspace MCP and catalog servers enabled for that issue. Codex can call their configured tools during a turn. The workspace broker enforces file revisions, worktree boundaries and GitHub publication permissions on each operation. The launcher applies this policy to existing operator TOML files at session start.

For GitHub Actions failures, `github_check_logs` reads the workflow run, job, failed steps and runner output using the setup token. Give the token **Actions: Read** on the configured repository. Pass the PR number and published `headSha` to list runs. Add `runId` to list jobs or use a `jobId` from the PR check to read its failure excerpt directly. For more output, start at byte `offset: 0` and follow `nextOffset`. Lists use `page` and `nextPage`. The response identifies the PR head, the current test merge commit when available, and the head recorded by Actions. A workflow can check out a different revision. Its checkout step records what it built. The worker validates the PR revision and workflow attempt and reports access or retention errors from GitHub.

When the worker requests a merge, the publisher verifies the assigned issue, repository, reviewed head, live base branch, head checks, review decision and GitHub merge state. Each blocker has a next step.

| GitHub condition | Worker behavior |
| --- | --- |
| Conflicting or behind the base | Continue on the existing PR. Read `github_merge_conflicts` with the PR number and both current SHAs. Inspect the merged text, common ancestor, PR head or base for each reported path. |
| Unsupported conflict | Report the affected paths and reason. Release the worker slot at the end of the turn and revisit the PR on the polling interval. |
| Draft | For review-only work, return the PR and its check results. For an authorized merge, wait for the maintainer to mark the PR ready. |
| Failed checks | Read the failed job and step with `github_check_logs`. Compare the affected files on the current base and published head using `github_pr_source`, repair the existing PR, and verify the new head with GitHub checks. Other providers supply check links and annotations through `github_pull_request`. |
| Pending checks, pending mergeability or required review | Finish the turn and recheck the submitted head and base on the configured polling interval. |

When a dependency merges into the configured base during an issue run, Codex can call `workspace_refresh_base` with `{}`. Symphony fetches the base, verifies the assigned branch, and fast-forwards the live checkout when Git can preserve local work. The result identifies the revision on success or explains what prevented the update. A subsequent issue attempt performs the same check automatically.

**Issue attachments.** Codex uses `github_list_attachments`, `github_download_attachment` and `github_read_attachment` for GitHub uploads and embedded Marker.io screenshots. A Marker.io report’s linked original and preview appear as one screenshot. Codex can view it with `encoding=image`. The tracker credential authenticates the verified GitHub attachment request. Signed storage redirects receive their own URL. Files stay outside the repository and the assigned issue’s SDK and development checks receive a read-only mount. If a GitHub attachment requires interactive sign-in, the operator can supply the original under **Issues → GitHub attachments**. [Operator guide](../../docs/UserGuide.md#github-issue-attachments)

The `github_pr_source` tool fetches the configured private repository and verifies the assigned PR head and base SHAs. Omit `path` to list the files that differ between the two revisions, or read a repository-relative path with `side` set to `base` or `head`. Use `.` to browse the root and `nextOffset` for directory or change-list pages. Regular files up to 256 KiB return UTF-8 text or base64 bytes. These reads preserve pending edits in the issue worktree. A successful disposable worktree build and a successful hosted check each apply to the source they actually tested.

To update a conflicting branch, the worker submits `reconcile_pull_request` with `number`, `headSha`, `baseSha` and `resolutions`. Each conflicting path takes complete UTF-8 `text` or a `take` value of `head` or `base`. Selecting a deleted side removes that file. An empty list brings in a base that merges cleanly. Git preserves the other files from both branches and publishes a two-parent commit to the reviewed PR branch. Protected paths, structural conflicts and non-regular files are reported for separate resolution. Publication accepts up to 32 resolved paths and up to 256 KiB per edited file within the existing proposal size limit.

Continuation recovers a recorded repair by its expected commit SHA. If the PR branch still points to the reviewed parent, the same request can publish that exact commit using a Git ref lease. An advanced branch requires fresh revisions. The worker verifies the repaired head and submits a fresh merge request. A blocker that requires a status comment supplies a stable `statusRequestKey` and reports the state of any earlier comment using that key.

**External publication** is available for installations that keep their writer in an operator environment. An installation record created before this setting retains its existing publication policy until migrated. For this mode:

1. Codex calls `github_propose`. Review the returned ID with `sudo symphony-github-publication review --id "$id"` and obtain the expected immutable repository ID with `gh api repos/OWNER/REPO --jq .node_id`.
2. Run `sudo symphony-github-publication approve --id "$id" --confirm "$digest" --repository-id "$repo_id"`. Codex can request execution with `github_execute_approved`.
3. Claim the request with `sudo symphony-github-publication claim --id "$id" --confirm "$digest"`. Transfer the JSON through an authenticated operator channel, publish from the credentialed machine and record its receipt on the VM.

```sh
python3 -I -B deploy/azure-marketplace/github_publication.py publish \
  --confirm "$digest" --repository "$owner/$repo" --repository-id "$repo_id" \
  --base "$base" < claimed.json > receipt.json
sudo symphony-github-publication record --id "$id" --confirm "$digest" < receipt.json
```

Use one trusted external publisher and keep its persistent replay journal. Repeating a completed submission returns the stored receipt. If a request stopped while applying, inspect the issue, comment, branch or PR on GitHub and reconcile the exact effect before recording its receipt. GitHub comments, new issues and PR bodies carry the proposal ID. Branch names include both the assigned issue and proposal ID. The reviewed `read_issue` and `read_pull_request` operations also support private repository reads through the operator credential.

When using the external publisher, pass `--trusted-workflow-path .github/workflows/cd-release.yml` to `github_publication.py publish` for each workflow it may change. The VM catalog must also allow the path when the proposal is created.

**Codex tool configuration.** Each issue has a persistent `/home/symphony/.codex/issues/<issue-key>/config.toml`. Codex can inspect the tool catalog, read this file and save a new revision with `list_tool_catalog`, `read_tool_config` and `save_tool_config`. The next Codex session for that issue loads the chosen web search mode and MCP tools. Other issues retain their own choices. This configuration enables two OpenAI documentation tools.

```toml
web_search = "live"

[mcp_servers.openai_docs]
url = "https://developers.openai.com/mcp"
enabled_tools = ["search_openai_docs", "fetch_openai_doc"]
```

The initial catalog includes the OpenAI documentation and Microsoft Learn HTTPS MCPs. In **Configuration → tool-catalog.json**, register a reviewed HTTPS endpoint, its allowed tool names and any public web hosts. Open **Codex settings → Add MCP server**, choose the catalog entry and tools, then select **Add to draft** and **Save changes**. You can also edit the full TOML source there. The issue-local TOML can select approved tools and override the instance web search mode. Remove an instance MCP from its TOML before revoking its catalog entry. Previously saved issue selections are rechecked when the next session starts. The context service reads the current catalog on each new connection.

Marketplace readiness exercises the file tools without model credentials. An API-key-backed model turn and provider-managed web search require valid model access and quota. The launcher fetches Key Vault credentials before service startup. Open **Instance → Credentials** to rotate a configured provider credential.

## Configure and package

From the repository root:

```sh
cd deploy/azure-marketplace
python3 -m unittest -v
python3 package.py --tracking-id "$MARKETPLACE_TRACKING_ID" --out ../../../symphony-marketplace-build
pwsh -NoProfile -File ./test-marketplace-package.ps1 -PackagePath ../../../symphony-marketplace-build/symphony-marketplace.zip
```

The ZIP has exactly `mainTemplate.json` and `createUiDefinition.json` at its root. Linux CI produces it in the `symphony-azure-marketplace` workflow artifact. The release CD workflow rebuilds and tests it, then attaches `symphony-marketplace.zip` and its SHA-256 checksum to published GitHub releases alongside the existing runtime packages. This does not upload or publish an Azure Marketplace offer.

In **Hosting**, enter the Linux recovery administrator username. Direct ARM deployments can set `recoveryAdminUsername`, which defaults to `symphonyops`. Choose **Generate new key pair** to have Azure create the recovery SSH key as part of **Review + create**. Download the private key when prompted and store it in your approved recovery location. The operator can also use an existing Azure key or paste an existing OpenSSH public key. The Symphony VM receives only the public key; the template does not open port 22 or enable password login. For non-portal deployment, supply an OpenSSH public key through `sshPublicKey` or an existing Azure SSH public key resource ID through `recoverySshKeyResourceId`. The deploying principal needs read access to a referenced public key resource and permission to create and generate one when using the new-key option.

The package check extracts the submission ZIP and runs the pinned Microsoft toolkit on both templates. To use a local toolkit installation, pass `-ToolkitManifest /path/to/arm-ttk.psd1`. CI and release packaging run this check before uploading the ZIP. Review the [ARM template test toolkit](https://learn.microsoft.com/en-us/azure/azure-resource-manager/templates/test-toolkit) and the [Create UI Definition sandbox](https://learn.microsoft.com/en-us/azure/azure-resource-manager/managed-applications/test-createuidefinition). Validate the template with `az deployment group validate` and test a disposable customer-tenant deployment before submitting the ZIP under the Partner Center [Azure Application solution template plan](https://learn.microsoft.com/en-us/partner-center/marketplace-offers/plan-azure-app-solution-template). Test the generated-key download, both existing-key choices, both credential modes, least-privilege vault role and the administrator helper in that preview/lab. Offline tests cannot verify portal handoff or Graph consent. Run Command waits for engine health and an anonymous HTTPS 401 through the gateway. A failed startup fails provisioning; check the command's instance view and VM systemd logs.

## Configure and edit the instance workflow

The Marketplace wizard and `setup-symphony.sh` use the same Symphony installer to generate the initial workflow. Set the repository, base branch, execution labels, instructions and runtime limits in **GitHub and runtime**. Fresh installs poll every 600 seconds, allow five concurrent agents and allow 20 turns per run. The one-hour turn timeout and five-minute stall timeout are separate controls. Azure supplies the instance identity, private listener, Key Vault references and durable container paths.

The default instructions cover issue comments and attachments, dependencies, build and test, a ready-for-review PR with `Closes #xx`, and review follow-up after an AI response or 30 minutes. Codex publishes changes and receives GitHub receipts through the configured publisher. The execution labels, repository permissions and branch rules govern work. Managed dispatch also checks the signed lease.

After deployment, sign in as an Entra operator and open **Configuration**. Each file has **Validate**, **Save changes** and **Reload** controls. The editor keeps drafts while switching files and returns HTTP 409 for a stale revision. **Reporting options** controls optional test, documentation and handoff summaries.

| File | Operator settings | When changes apply |
| --- | --- | --- |
| `WORKFLOW.md` | Worker instructions, labels, milestones, issue filters and states, polling, concurrency, turns, retry backoff, per-state capacity, cleanup policy and hook/Codex timeouts | Next workflow access |
| `config.toml` | Codex model, reasoning, context limits, instructions, web search and catalogued HTTPS MCPs | Next Codex session |
| `appsettings.json` | Logging levels, polling/capacity defaults and coordination lease TTL | Logging reloads live. Restart for startup options. |
| `tool-catalog.json` | Reviewed MCP URLs with allowed tools and public web host names | New tool connections and sessions |

Execution requires every configured label. New installs suggest the `symphony` queue label. Leave this field empty to use the other workflow filters alone. The installed profile accepts up to ten distinct labels, a polling interval of 30000–3600000 milliseconds, one to five concurrent agents and a positive turn limit. Azure owns repository identity and base branch, worktree paths, host bindings, credentials, executable hooks, the model provider and worker isolation.

Choose **Codex settings → Model and reasoning** to see the models and reasoning levels advertised by the CLI in the release image. The image ships Codex 0.177.4, whose built-in catalog offers `gpt-6.3-astra` with Persistent reasoning alongside the 6.2 models. The picker reloads the active connection’s catalog on open and every five minutes while visible. **Refresh models** requests it again; Codex may still use its cache or bundled catalog. A model that requires a newer CLI still requires a compatible image. **Apply to draft** and **Save changes** update the instance defaults for the next worker session.

The installer seeds `/var/lib/symphony/config/WORKFLOW.md` and `appsettings.json` on the data volume and `/home/symphony/.codex/config.toml` on the Codex volume. The active files survive service restarts. Read-only installation records supply the workflow and worker policy. The launcher marks repository-local configuration as untrusted for each session so Codex leaves the operator’s TOML revision intact. The operator tool catalog lives at `/var/lib/symphony-marketplace/tools/tool-catalog.json` on the existing VM disk.

**Live logs** and the optional **Log drawer** show the latest 200 matching records. **Significant events** keeps dispatches, retries, tool results and alerts visible. Choose **All events** for protocol details such as message fragments or rate-limit updates. Use **Issue** to follow an exact issue number. Turn on **Follow live** to receive new matching records. Pausing or hiding the tab closes the connection. Resuming catches up from the last durable event ID. Search, level, issue and event detail also apply to the NDJSON export, which includes all matching retained rows up to its starting cursor. These routes use the same Entra operator gateway as the configuration editor.

**Instance → Rates & limits** shows recent token throughput, lifetime averages and any provider-reported quota windows. With API-key authentication, Codex may supply only a limit identifier. **OpenAI account limits** opens the configured organization limits. Refreshing this page reads Symphony’s recorded telemetry.

Use the Marketplace ZIP with its matching Symphony image. Earlier deployments with a single read-only workflow retain their existing editor mode. To replace installation-level settings, drain the instance, back up state and install in a fresh resource group with the revised inputs.

Deployment outputs:

| Output | Purpose |
| --- | --- |
| `portalUrl` | Browser dashboard, redirects to tenant sign-in when signed out |
| `apiBaseUrl` | Prefix for Symphony v1 APIs, authenticated browser session or approved Entra bearer |
| `healthUrl` | Protected API health, not an anonymous health page |
| `entraRedirectUri` | Exact Entra Web callback |
| `vmName` | VM operator diagnostics and recovery |

## Admission and security boundaries

- Standalone polls on startup. Review the repository’s execution labels before installing or resuming. Managed dispatch waits for signed, generation-bound renewals from your controller. Check **Instance → Issue dispatch** or `GET /api/v1/management/status` to see the configured mode. In managed mode, `lease_not_renewed` with a null epoch means this engine process has yet to receive its first valid renewal.
- The provided default workflow is for routine source-code maintenance in a trusted repository, with workspace-write sandboxing and repository-controlled review and merge permissions. The model process runs in the engine. File operations and repository checks run in separate per-worktree containers. In managed mode the engine resolves the signing key. Docker host administrators can inspect the engine configuration. The instance remains a single-repository trust boundary. Do not share the VM, credentials, trust domain or execution labels with untrusted tenants or unreviewed issues. A hostile-workload offering needs separately isolated agent runtime and a separate verifier or signing trust boundary.
- The VM identity is used by the host to read Key Vault; Docker forwarding to IMDS is blocked before any container starts. No host identities, privileged containers or host-mounted Docker control are provided to the worker. Keep the existing network and ingress rules and do not expose the raw engine listener. Restrict who can run Azure VM Run Command.
- Cross-origin state-changing requests and requests with neither same-origin context nor bearer auth are blocked at ingress. API routes require the gateway's auth even if a caller supplies identity-looking headers. Management API methods are for the approved group only and a lease renewal still requires the Symphony signature. Do not publish a no-auth status API.
- This is a pilot package, not evidence of a tested Azure install or Microsoft certification. Verify anonymous portal redirect, anonymous API 401, correct signed Entra cookie and bearer access, wrong issuer/audience and missing-group denial, failure of cross-origin mutation, absence of ports 22/8080, managed identity isolation, private repo clone, isolated Codex workspace edits and offline repository checks, standalone first-poll dispatch, managed idle boot and expiry, pause/drain, and managed-disk persistence across controlled reboot. Run tests with a disposable non-production repo, test credentials and synthetic issues only. Keep the offer unpublished until those checks pass.

The wizard checks the DNS label in the selected subscription and region before review. A failed check requires a retry. This check does not reserve the label. Azure makes the final allocation when creating the public IP, including for direct ARM deployments.

Copy the literal Tracking ID from Partner Center → Symphony → Plan overview → Community → Technical configuration. Set the non-secret repository Actions variable `MARKETPLACE_TRACKING_ID` to that exact value before release. The package carries the plan’s tracking ID in an empty attribution deployment. Local fixture packages are for tests only.

### Optional preview for the README installation heading

Supply the Key Vault HTTPS secret URI for a separate fine-grained GitHub PAT restricted to the one configured repository. The publisher needs issue read, contents write and pull-request write access. The host identity needs read access to this individual secret. Enter only the reference in the installer. The publisher and model service receive different systemd credentials. The worker receives neither credential. The model relay accepts only Responses requests to api.openai.com and requests a text-only answer. Codex proposes the replacement heading. The worker accepts one exact JSON edit and the publisher independently compares the entire proposed README with the approved base.

The timer is disabled on install. To opt in on the VM, record the repository's immutable GitHub node ID in a root-owned, mode 0644 file at /etc/symphony-docs-approved-repository and enable symphony-docs.timer. Remove that file and stop and disable the timer to revoke approval. An open issue must contain exactly docs-install-heading-v1 as its body and carry symphony-approved plus every label in its installation record. This preview can propose only the specific README.md installation heading correction in a draft PR.

### Optional Markdown formatting drafts

On a fresh install the formatting timer is installed and disabled. A VM administrator can opt in once for the configured repository with `sudo systemctl enable --now symphony-markdown.timer`. Disable and revoke active processing with `sudo systemctl disable --now symphony-markdown.timer`. The service stops with the timer or Marketplace service. Restarting a disabled timer requires administrator action.

Every five minutes the profile reads open GitHub issues bearing `symphony-approved` and every label in its installation record. A fixed SQL expression normalizes CRLF and produces one final newline. It treats the entire body as plain text. Before storing the proposal, the controller reads the issue again and checks its revision, labels, state and a 30-second deadline. Drafts are historical proposals for human review. Revocation stops new proposals and does not erase previously reviewed revisions.

On the VM, an administrator can inspect drafts using a read-only SQLite connection to `/var/lib/symphony-markdown/drafts.sqlite`. The `drafts` table contains repository, issue number, revision hash and proposed Markdown. Handle issue text as untrusted content when viewing or copying it. The profile makes only GitHub GET requests and uses the configured tracker credential. It does not edit issues, start Codex, or renew the general dispatcher lease.
