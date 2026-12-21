# Symphony User Guide

## What Symphony Does

Symphony is a `.NET 10` Windows-service-friendly orchestrator that watches GitHub issues, prepares a per-issue worktree workspace, runs a Codex app-server session, and keeps durable runtime state in SQLite for recovery and debugging.

In v1, Symphony ships with:

- GitHub PAT authentication
- EF Core + SQLite persistence
- Worker + HTTP API hosting
- Responsive dashboard UI served by the host root path
- Shared clone + per-issue git worktrees
- Permissive auto-approval for supported Codex approval requests
- Optional `github_graphql` client-side tool support during Codex sessions

## Quick Start

1. Set `GITHUB_TOKEN` in the environment.
   In PowerShell, set it in the same terminal session that will start Symphony:

```powershell
$env:GITHUB_TOKEN = "<token>"
```

   Verify the host process will see it before running:

```powershell
if ([string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN)) { throw "GITHUB_TOKEN is not set." }
```

2. Edit [`WORKFLOW.md`](../WORKFLOW.md) with your GitHub owner/repo and any label or milestone filters.
   If your hooks, Git credential helper, or agent commands use GitHub CLI (`gh`), complete the [GitHub CLI authentication prerequisite](#github-cli-authentication-prerequisite) before dispatching work.
3. Restore tools and build:

```powershell
dotnet tool restore
dotnet build Symphony.slnx --warnaserror
```

4. Run locally:

```powershell
dotnet run --project src/Symphony.Host
```

The repository launch profile already supplies `../../WORKFLOW.md`. If you want to pass the workflow path explicitly from the repository root, use:

```powershell
dotnet run --project src/Symphony.Host -- ../../WORKFLOW.md
```

5. Open the dashboard:

```text
http://127.0.0.1:<port>/
```

If you need the raw probe, the health endpoint remains available at:

```text
http://127.0.0.1:<port>/api/v1/health
```

If you are starting from a GitHub Release bundle instead of source, use [PackageGuide.md](PackageGuide.md) for the interactive installer flow.

### GitHub CLI authentication prerequisite

Install GitHub CLI (`gh`) when your workflow uses it, and check authentication under the same OS account and in the same environment that runs Symphony's hooks and Codex commands:

```sh
gh auth status
```

If an invalid `GH_TOKEN` or `GITHUB_TOKEN` supplies authentication, replace it through the execution environment's existing secret configuration, then run `gh auth status` again. For GitHub.com, `GH_TOKEN` takes precedence over `GITHUB_TOKEN`, and both override stored credentials; interactive login cannot repair an invalid overriding token. Do not blindly unset `GITHUB_TOKEN`, because Symphony's tracker may depend on it. See [GitHub CLI environment variables](https://cli.github.com/manual/gh_help_environment).

When authentication is missing or invalid and no environment token overrides stored credentials, complete the interactive login locally, then verify it:

```sh
gh auth login
gh auth status
```

For WSL deployments, run these commands inside the WSL distribution and Linux account running Symphony; a Windows login does not establish authentication there. Service and container deployments likewise need authentication available to their execution account and environment. Complete any interactive login before unattended jobs run.

Symphony's `tracker.api_key` authenticates its own GitHub API requests and the `github_graphql` tool. A successful API response (including HTTP 200) does not verify authentication for a separate `gh` invocation. Host-side GitHub CLI can use its own stored login or an environment token. Symphony removes tracker token variables from worker processes. Use the host-side tools for tracker access. See the [workflow and upgrade notes](WorkflowReference.md#existing-worktrees-on-upgrade). Verify with `gh auth status` without printing token values.

The checked-in workflow has `after_create` and `before_run` set to `null`; Symphony does not universally require `gh` for dispatch. This prerequisite applies when your configured hooks, Git credential helper, or agent commands depend on it. Git clone/fetch access and Codex login must also work in that environment.

## Workflow Settings

Symphony reads its runtime behavior from [`WORKFLOW.md`](../WORKFLOW.md).

See the [complete WORKFLOW.md reference](WorkflowReference.md) for every supported
option, defaults, validation, prompt variables and reload behavior. See the
[WSL upgrade guide](WslUpgradeGuide.md) for preserving configuration and state
when installing a new release.

When you use `dotnet run --project src/Symphony.Host`, the default SQLite file path from `appsettings.json` is created under `src/Symphony.Host/data/` if it is missing.

Important settings:

- `tracker.*`: GitHub endpoint, PAT, owner, repo, labels, milestones, and active/terminal states
- `agent.max_concurrent_agents`: default `5`
- `agent.max_turns`: max in-process continuation turns per worker session
- `codex.turn_timeout_ms`: per-turn timeout
- `codex.read_timeout_ms`: startup and sync request timeout
- `codex.stall_timeout_ms`: inactivity timeout enforced by the orchestrator
- `workspace.*`: shared clone, worktree root, base branch, and optional remote URL
- `hooks.*`: lifecycle hooks and timeout
- `server.port`: optional HTTP bind override

### Connect a ChatGPT subscription

Open **Codex settings → Connect ChatGPT → Get sign-in code**. Choose **Open OpenAI sign-in**, sign in to your ChatGPT account, and enter the one-time code shown in Symphony. If OpenAI asks you to enable device code authorization, enable it in ChatGPT’s security settings. The code expires in 15 minutes. You can reopen the dialog in the same tab or cancel and request a new code. [OpenAI’s Codex authentication guide](https://developers.openai.com/codex/auth/)

Symphony displays the account and plan after Codex verifies sign-in. New issue sessions and model discovery use that account and its subscription limits. One account serves the whole instance. Sign-in changes take effect independently of unsaved TOML edits. The Codex CLI stores its credentials in the service account’s private Codex volume. Device codes and tokens are excluded from Symphony’s activity and log export.

Use **Manage account → Disconnect account** to sign out. On Azure, an instance with a configured OpenAI API key returns to that key. A subscription-only installation waits for another sign-in before dispatching issues. On a self-managed host, new sessions use the previous Codex configuration.

### Choose a model and reasoning level

Open **Codex settings → Model and reasoning**. The **OpenAI model** list comes from Codex under the instance’s current connection. It reloads when you open the picker and roughly every five minutes while it is visible. Use **Refresh models** to check again without closing it. **Reasoning level** shows the levels that model supports. Select **Codex default** to inherit the model or **Model default** to inherit its reasoning level. **Apply to draft** updates the top-level `model` and `model_reasoning_effort` settings. Review the draft and choose **Save changes** to use it for new sessions. A model missing from the current catalog stays visible as the configured value until you choose a replacement.

Symphony validates Codex CLI 0.177.4. Its built-in catalog includes `gpt-6.3-astra` with Persistent reasoning, alongside the 6.2 models. Available options can vary by account. On self-managed hosts, upgrade the CLI on the Symphony service account’s executable path with `npm install -g @openai/codex@0.177.4`. Containers get the CLI from the Symphony image. New options appear without a Symphony release when the installed CLI advertises them for the active account. Codex can use its cached or bundled catalog, and models that require a newer CLI still need a CLI or image upgrade. Refreshing does not change saved defaults.

Use **TOML source** to edit the service account’s `config.toml` directly, including web search and existing MCPs. To connect an HTTPS MCP, choose **Add MCP server**. On Marketplace, select a server and its tools from the saved catalog. On a self-managed instance, enter its name, URL and optional tool list. **Add to draft** validates the proposed TOML.

![Choosing an OpenAI model and a supported reasoning level in Codex settings](images/codex-settings.png)

Open **Configuration** for workflow YAML and instructions, the host’s `appsettings.json`, and the Marketplace tool catalog. Switching files keeps unsaved drafts. Leave masked credentials at their original keys to preserve their values. If another operator saves first, copy your draft and reload the current file before reapplying it.

On Azure Marketplace, open **Environments** to add development images and name the commands each can run. Choose a default for the project, or give different services their own image. To delegate a task to Codex Cloud, connect a published environment and remote branch, then choose **View tasks**. Worker delegation is optional for each connection. [Development environments and Codex Cloud](../deploy/azure-marketplace/README.md#development-environments)

For an Azure Marketplace project that maintains its own GitHub Actions, choose **Configuration → tool-catalog.json → Trusted workflows**. Enter one full workflow path per line, such as `.github/workflows/cd-release.yml`. Choose **Apply to draft**, then **Save changes**. Workers can publish those files on their assigned PRs using the configured repository credential. Give that credential workflow write access. Clear the list and save to protect every workflow again.

`tracker.api_key` supports `$ENV_VAR` indirection. Symphony validates that required secrets exist without logging their values.

If you see `missing_tracker_api_key`, the workflow value usually looks correct and the problem is that the current host process does not have the referenced environment variable. This often happens when:

- `GITHUB_TOKEN` was set in one shell but `dotnet run` was started from another shell, the IDE, or a Windows Service
- the variable name in `WORKFLOW.md` does not exactly match the environment variable name
- the variable is present but empty or whitespace

Select the repository name in the Control Room header, or **Configuration → Project colour**, to choose from ten primary colours. Selecting a swatch previews its shades on the dashboard. **Save colour** shares the choice with everyone viewing that repository on this instance. **Cancel** restores the saved palette. The colour survives host restarts and switching repositories. New projects start with Forest. Health, warnings and errors retain their status colours.

## Runtime API

Use **Pause** in the Control Room header to hold new issues and queued retries. Active runs can finish, and the dashboard shows how many are still running. The pause survives a host restart. Select **Resume** (the play icon) to enable dispatch and check for work immediately. Both buttons are available on every dashboard page.

Symphony exposes these HTTP endpoints:

- `GET /`: dashboard for host health, workload, tokens, activity, leases, and issue drill-down
- `GET /api/v1/health`: liveness/health checks
- `GET /api/v1/runtime`: current workflow/config snapshot
- `GET /api/v1/workflow`: masked editable source with an opaque `contentRevision` and `effectiveLoadedRevision`; these differ if a broken file was rejected and the last valid workflow remains active
- `POST /api/v1/workflow/validate`: validate a draft's YAML and prompt syntax without changing the file
- `PUT /api/v1/workflow`: validate and atomically save a draft with `expectedRevision` (or the `contentRevision` returned by GET); stale revisions return HTTP 409 with `workflow_revision_conflict`, and a missing revision returns HTTP 428
- `GET /api/v1/config` lists the instance files. `GET /api/v1/config/{kind}` returns their text and revision. Use `host`, `codex` or Marketplace `tools`.
- `GET /api/v1/appearance` returns the current repository, its saved primary colour and all ten choices. Operators can send `projectId`, `expectedColour` and `primaryColour` to `PUT /api/v1/appearance`. A stale repository or selection returns HTTP 409.
- `POST /api/v1/config/{kind}/validate` and `PUT /api/v1/config/{kind}` accept `{"text":"…","expectedRevision":"…"}`.
- `GET /api/v1/logs` returns the newest 200 matching records and a cursor. `GET /api/v1/logs/stream?after=N` streams SSE and resumes from `Last-Event-ID`. `GET /api/v1/logs/export` downloads matching retained records as NDJSON. All three accept `detail=significant` (default) or `detail=all`, a search term (`q`), a log level (`level`) and an exact issue identifier (`issue`). Encode the hash in a GitHub issue identifier, for example `/api/v1/logs?issue=%2332&detail=all`.
- `GET /api/v1/state` returns running sessions, retries, tracked issue counts, recent activity, lease state, token and runtime totals, and the latest provider payload in `rate_limits`. The nullable `rate_limits_reported_at` contains its recorded timestamp while the source event is retained.
- `GET /api/v1/<issue_identifier>`: issue-specific runtime/debug view
- `POST /api/v1/refresh`: queue an immediate best-effort poll/reconcile cycle
- `GET /api/v1/management/status`: current persisted pause state, active run count, pending retry count, and quiescence
- `POST /api/v1/management/pause`: persist a dispatch pause immediately; active runs continue
- `POST /api/v1/management/drain?timeout_ms=30000`: pause and wait for active runs to finish; returns `200` only when quiescent, or `202` with state `draining` on timeout. The timeout may be 0–300000 ms; invalid values return `invalid_drain_timeout`.
- `POST /api/v1/management/resume`: clear the pause and queue an immediate refresh

Pause, drain, resume, and status are idempotent. A paused host still reconciles existing work and retains pending retries without dispatching them. The pause survives process restart. The management API is intended for a device-local supervisor over loopback; do not expose the unauthenticated host port directly to a network.

### Standalone and managed dispatch

The Azure Marketplace installer defaults to standalone dispatch. Symphony polls the configured repository on startup, claims eligible issues in SQLite and maintains worker heartbeats on the VM. The pause state survives a restart. To confirm the selected mode, open **Instance** in the dashboard or read the `dispatchMode` field from `GET /api/v1/management/status`. The Marketplace guide includes the procedure for converting a managed preview. [Azure Marketplace setup](../deploy/azure-marketplace/README.md#switch-a-running-preview-to-standalone)

Under **Instance → Host & coordination**, each lease shows its owner, active or expired status, and last update. A worker shows its issue number when the snapshot includes the corresponding run. Expand a lease to inspect its full name, owner ID, and exact acquisition, update, and expiry times.

![Coordination leases with the worker for issue 37 expanded to show its full lease name, owner and timestamps](images/control-room-leases.png)

### Managed dispatch lease

For backplane-managed instances, set `ManagedLease:Enabled=true` in host configuration and
provide `ManagedLease:InstanceId`, `ManagedLease:GenerationId`, and
`ManagedLease:SigningKeyReference=$ENV_VAR`. The referenced environment variable must contain
at least 32 characters and be available under the Symphony service account. Managed mode
starts without dispatch permission, even if SQLite contains a lease from a previous process.
Startup terminal cleanup waits for a current lease and runs when the worker next wakes.

The device-local supervisor forwards a backplane-issued lease to
`PUT /api/v1/management/lease` as JSON with `instanceId`, `generationId`, `epoch`,
`issuedAtUtc`, `expiresAtUtc`, and base64 `signature`. The signature is HMAC-SHA256 over the
UTF-8 string `instanceId\ngenerationId\nepoch\nissuedUnixMilliseconds\nexpiresUnixMilliseconds`,
using the key referenced in configuration. The default maximum lease is 60 seconds with a
5-second conservative clock-skew allowance. The backplane must keep leases for an execution
scope exclusive across generations. It must let the old generation's lease expire or prove it
fenced before issuing a replacement lease.

Status includes `currentEpoch`, `leaseExpiresAtUtc`, and `dispatchDeniedReason`. A valid
renewal is idempotent; stale epochs and wrong generations are rejected. Lease expiry blocks
new dispatch and cancels active Codex process trees without waiting for a poll or network
response. Resume also requires a valid lease in managed mode.

The state and issue endpoints read committed SQLite data. On file-backed installations, private connection caches let dashboard refreshes read a consistent snapshot while workers write updates. Upgrading a standard installation applies this to its existing database.

A `worker_lease_renewal_delayed` warning means Symphony will retry a worker heartbeat while its last confirmed lease is valid. If renewal still cannot complete by that lease’s expiry, Symphony cancels the worker and records `worker_lease_expired`.
Dashboard and `/api/v1/state` token totals are derived from absolute Codex usage snapshots such as `thread/tokenUsage/updated` and `total_token_usage`. Delta-only payloads like `last_token_usage`, and generic `usage` maps on ordinary notifications or turn events, are ignored to avoid double-counting, so totals only advance when Codex emits a new absolute snapshot.
The overview activity feed, issue timeline and default log view show significant events. These include dispatches, retries, completed checks, failed tools, warnings, errors and critical records. Choose **All events** for thread status changes, streamed output fragments, token and rate-limit notifications, automatic approvals and empty acknowledgements for routine work such as reading files. Token totals and the latest rate-limit snapshot still use the underlying agent updates.
Tracked issue summaries refresh cached GitHub states for previously seen issues, so the dashboard and `/api/v1/state` continue showing `Closed` counts after issues leave the active set. When a tracked retrying issue becomes terminal, Symphony releases its retry reservation and runs the same terminal workspace cleanup used for closed running issues and startup sweeps.
Per-issue worktree branch creation does not configure upstream tracking. Shared-clone Git mutations are serialized inside the host process and across processes with a `<shared_clone_path>.lock` file, and Symphony fetches the configured base branch into a private `refs/symphony/origin/<base_branch>` snapshot instead of broadly pruning `refs/remotes/origin/*`.
Before each attempt, Symphony fast-forwards a reused or reattached issue branch when the configured base has advanced. The assigned worktree picks up dependencies merged since the previous attempt. Git preserves compatible staged, unstaged and untracked edits. When incoming changes would overwrite local files, the histories have diverged, or a Git operation is in progress, the worker receives the reason and keeps its work. Marketplace Codex can also call `workspace_refresh_base` during a turn when a dependency has just merged.

On desktop, the issue list and its selected detail appear side by side. On a phone, selecting an issue opens its details with a **Back to issues** link. **View issue logs** filters the journal and export to that exact identifier.

**Log drawer** keeps recent records alongside the current view. Both the drawer and the full log page let you choose event detail and filter by **Issue**. Select a suggested issue or type an exact identifier. Entering `32` selects `#32`. Clear the field to see all issues. The full log page’s URL preserves the selected issue and event detail for sharing or reloading.

Enable **Follow live** to receive matching records as they arrive. Turning it off holds the snapshot. Turning it back on catches up from the last cursor. The browser remembers this preference and releases the connection when the viewer closes or the tab is hidden. **Open full logs** adds search, level filtering and NDJSON export. The export uses your current filters. Navigation, dialogs and new records respect the system’s reduced-motion setting.

![The log drawer following events for a selected issue in the sample repository](images/control-room-logs.png)

Overview and issue activity use the host snapshot clock to show elapsed time. A newly received event ahead of that snapshot displays **Just now**. Hover over the event time for its recorded date and time. Live logs show the local date and time directly. Retry countdowns use the scheduled due time and show overdue retries as ready now.

The workflow editor writes back to `WORKFLOW.md` after validating the updated YAML and prompt body, so broken edits are rejected before they replace the on-disk workflow file. Validation and management errors contain codes and generic messages so inline secret values are not returned.

### GitHub issue attachments

Codex can download the original bytes of any GitHub upload on its assigned issue, including comments, linked pull requests and reviews. Embedded Marker.io screenshots appear in the same list. Symphony downloads the full-size image when the issue links it and uses the linked preview if the original is unavailable. `github_list_attachments` returns the issue’s uploads and linked PR numbers. Pass `pullRequest` to list that PR’s uploads. `github_download_attachment` returns a private local path, byte count and SHA-256 digest. `github_read_attachment` reads UTF-8 or base64 in pages, or opens a supported image for the model.

Open **Issues → your issue → GitHub attachments → View attachments** to inspect the same sources. **Download** uses the instance’s GitHub credential for GitHub uploads. Marker.io screenshots use the image link from the issue. Clicking their filename opens the GitHub source containing that link. If GitHub requires your browser session, open the file link from the panel, save the original and choose **Upload original** on its row. The worker can use it on the next download. **Remove copy** clears a saved file from this instance.

Symphony stores each file outside the Git worktree. Isolated Marketplace checks can read the returned path or use `SYMPHONY_ATTACHMENTS_DIR`. Terminal issue cleanup removes the saved inputs. Uploads are streamed up to GitHub’s 100 MiB attachment limit. [GitHub’s file attachment documentation](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/attaching-files)

### Rotate Marketplace credentials

Open **Instance → Credentials** to see which Key Vault versions the instance currently uses. Choose **Rotate** beside **GitHub token**, **OpenAI API key** or **Microsoft Entra client secret**. Paste a fresh provider-issued value into the masked field, or select **Existing Key Vault version** to activate a version already stored in the configured vault. For an Entra client secret, use the **Value** from the existing app registration. A ChatGPT-only installation manages Codex sign-in under **Codex settings → Codex account**.

Select **Verify and rotate**. **Latest rotation** shows whether Symphony is verifying the credential, waiting for active work or restarting. After a healthy restart the status becomes **Active**. A failed activation restores the previous version. Keep the old credential valid until you confirm the replacement works, then retire it at the provider. A customer-managed vault can support rotation using read access, or grant permission to store replacement values per secret. [Marketplace setup and rotation](../deploy/azure-marketplace/README.md#rotate-provider-credentials)

### Rates and limits

Open **Instance → Rates & limits** or bookmark `/#instance/rates`. **Recent throughput** measures the change in total, input and output tokens between two successful dashboard snapshots. Rates are tokens per wall-clock minute across all agents. The card shows the measured interval. **Refresh** reads a new snapshot and **Auto refresh** samples every 15 seconds while the page is visible. A zero means the counters held steady. The first sample supplies a baseline.

**Lifetime throughput** shows accumulated tokens and their average per agent minute. Agent runtime adds overlapping attempts and includes completed work. **Provider rate limits** shows the latest reported quota windows, usage percentages, reset times, plan and credits when supplied. Reset timestamps use the browser’s local time zone. An elapsed reset stays marked until the provider sends a newer report. Some API-key deployments report only a limit identifier. On Azure Marketplace, **OpenAI account limits** opens the provider’s configured limits.

![The rates page showing measured token throughput and two provider quota windows in the sample repository](images/control-room-rates.png)

## Codex Session Behavior

For Codex app-server runs, Symphony:

- starts one app-server subprocess per worker attempt
- checks the installed CLI's model catalog and selects the account default when the configured model is unavailable
- reuses the same `threadId` across continuation turns
- treats failed or interrupted `turn/completed` statuses as run failures, with the Codex error in the attempt diagnostics
- refreshes the GitHub issue state after each successful turn
- continues on the live thread until the issue leaves the configured active states, stops matching the configured labels or milestone, or `agent.max_turns` is reached
- keeps parsing strictly on stdout only
- treats stderr as diagnostics only

For label-gated workflows, the agent can remove the execution label after implementing, verifying, pushing, and opening a PR. Symphony checks the same label and milestone filters between turns, during running-issue reconciliation, and before scheduling a successful continuation retry. All configured labels must still be present (case-insensitive); milestones match by title or number. Losing eligibility stops continuation and releases the worker claim. Reconciliation then applies the configured workspace cleanup policy after finalization. Codex reviews leftover Git changes, completes useful work through an issue PR, and records a reason when the changes can be discarded. The worker can open a follow-up PR after the original has closed. See [workspace cleanup](workspace-cleanup.md). Workflows without label or milestone filters retain their existing state-based behavior. Persisted retries are checked against current candidates before dispatch after a restart.

### Approval and Tool Policy

The current v1 trust posture is permissive:

- command/file approvals are auto-approved
- user-input requests fail the run immediately
- unsupported dynamic tool calls return a structured failure result and the session continues
- supported tool execution failures return a structured failure result and are recorded as `tool_call_failed`
- Self-managed sessions advertise `github_graphql` using Symphony’s configured GitHub endpoint and PAT. Azure Marketplace sessions use the workspace MCP for GitHub reads and reviewed writes. One repository-scoped setup PAT can serve both.

`github_graphql` accepts either:

- a raw GraphQL query string
- an object with `query` and optional `variables`

Only one GraphQL operation is accepted per tool call.

## Workspace Safety

Symphony enforces these safety rules:

- workspaces must stay under the configured workspace root
- issue identifiers are sanitized before being used in directory names
- non-directory collisions at workspace paths fail fast
- hook scripts run inside the issue workspace only
- temp hook files are cleaned up after execution

Lifecycle hooks:

- `after_create`: fatal on failure
- `before_run`: fatal on failure
- `after_run`: best effort
- `before_remove`: best effort

## Logs and Diagnostics

Symphony stores durable operational data in SQLite:

- workflow snapshots
- issue cache
- runs and run attempts
- sessions
- retry queue
- workspace records
- event log
- leases and dispatch claims
- a single row of aggregate accounting for pruned runs

Issue/session-related diagnostics include `issue_id`, `issue_identifier`, and `session_id` where applicable. Token-bearing auth strings and common PAT formats are redacted from persisted diagnostics.

When GitHub confirms a configured terminal state (`Closed` by default), Symphony removes the issue's worktree and all of its issue-specific SQLite records: cached details, runs, attempts, sessions, retries, dispatch claims, workspace records, and events correlated by issue, run, attempt, or session. This runs at startup and on each polling cycle, including for older history that no longer has a cache row. A running worker must finish before records are deleted, and another live instance's work is preserved. Failed or incomplete workspace removal keeps recovery records and retries cleanup on a later tick; tracker errors or missing results do not authorize deletion. Pausing dispatch still allows cleanup.

After cleanup the issue no longer appears in tracked counts, recent activity, or per-issue drill-down; `GET /api/v1/{issueIdentifier}` returns `404`. Lifetime tokens, runtime seconds, and the latest rate-limit snapshot remain available through the dashboard and state API, using one accounting row with no issue identifiers. Reopening an eligible GitHub issue lets Symphony discover it afresh. GitHub remains the history source; cleanup does not change GitHub issues, PRs, or repository refs, and does not rewrite external operational logs or shared workflow configuration.

Each worker has its own attempt lease in `instance_leases`, renewed at least every 10 seconds independently of the poll lease. The lifetime lease remains active through shutdown hooks and final persistence, so another instance cannot mistake the worker for an orphan between ticks or remove its workspace early. The heartbeat also observes stop requests from other instances. If an instance dies, its worker lease expires and permits recovery. Legacy events containing only an issue ID are refreshed during polling; GitHub supplies the issue number used for safe workspace cleanup. Missing identifiers defer cleanup until a later successful refresh.

The schema migration adds the accounting table automatically at startup. SQLite reuses pages freed by deletion, so row counts and future polling work shrink without running a blocking `VACUUM` during dispatch. The database file may retain its previous allocated size. Back up the database before an upgrade if you need to retain closed-issue diagnostics: successfully pruned history is not recoverable from a migration rollback.

Cleanup uses a durable `cleanup` dispatch claim to reserve the affected issue while hooks and filesystem operations run. Other issues can continue writing state during removal. A failed/interrupted cleanup retains that reservation until a later cleanup succeeds or the tracker confirms the issue is eligible again. Upgrade all instances sharing a database together: older versions do not understand cleanup reservations.

### Dispatched job shows "Session not started" and zero turns/tokens

These symptoms mean no session ID or turn/token activity has been recorded yet; they do not identify a single cause. Symphony prepares the Git workspace and runs configured `after_create` and `before_run` hooks before starting the Codex session. Check the issue's recent events, attempt diagnostics, and host logs to locate the last completed step.

If that path uses `gh` (directly or as a Git credential helper), check `gh auth status` in the execution environment. Replace an invalid environment token through the existing secret configuration; use `gh auth login` locally only when no environment token overrides stored credentials, then verify again as described above. Missing GitHub CLI authentication was resolved by interactive login in a reported WSL setup using Symphony 0.1.11 and Codex 0.163.0, even though Symphony's configured GitHub API requests returned HTTP 200. It is one possible cause, not a diagnosis for every stalled job. If authentication is valid, investigate Git clone/fetch access, workspace locks, hook failures/timeouts, and Codex startup diagnostics.

A background Codex daemon alone does not establish that a Symphony job is active: Symphony starts an app-server subprocess per worker attempt. Confirm the specific issue's session ID and subsequent activity in the dashboard or `GET /api/v1/<issue_identifier>`, correlated with host logs. Keep credentials out of logs, issue reports, and chat.

## Testing

Recommended local validation:

```powershell
dotnet build Symphony.slnx --warnaserror
dotnet test Symphony.slnx --no-build
```

Real GitHub integration tests are opt-in:

```powershell
$env:SYMPHONY_RUN_REAL_INTEGRATION_TESTS = "1"
$env:GITHUB_TOKEN = "<token>"
dotnet test tests/Symphony.Integration.Tests/Symphony.Integration.Tests.csproj --filter RealIntegrationTests
```

If the opt-in flag is not set, the real integration test is reported as skipped.

## Dashboard Assets

The dashboard is a static frontend served by `src/Symphony.Host`:

- Tailwind source: `src/Symphony.Host/Styles/dashboard.css`
- Generated CSS: `src/Symphony.Host/wwwroot/assets/dashboard.css`
- Client script: `src/Symphony.Host/wwwroot/assets/dashboard.js`

To rebuild the CSS after UI changes:

```powershell
Set-Location src/Symphony.Host
npm install
npm run build:css
```

## Containers

For container deployment, mounted workflow/config, and compose artifacts, see [ContainerGuide.md](ContainerGuide.md).
