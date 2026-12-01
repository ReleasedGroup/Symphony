# Symphony

Symphony is a `.NET 10` service that orchestrates coding-agent work from GitHub issues.

Current scaffold includes:

- Worker + HTTP API host (`src/Symphony.Host`)
- Responsive dashboard UI at `GET /`
- EF Core + SQLite persistence baseline with migrations
- Multi-project architecture (`Core`, infrastructure adapters, tests)
- Runtime endpoints:
  - `GET /`
  - `GET /api/v1/health`
  - `GET /api/v1/runtime`
  - `GET /api/v1/state`
  - `GET /api/v1/<issue_identifier>`
  - `POST /api/v1/refresh`
  - `GET /api/v1/management/status`
  - `POST /api/v1/management/pause`, `/drain`, `/resume`

## User Guide

See the full guide at [docs/UserGuide.md](docs/UserGuide.md).

Container deployment guidance and sample artifacts are in [docs/ContainerGuide.md](docs/ContainerGuide.md).

Release bundle installation guidance is in [docs/PackageGuide.md](docs/PackageGuide.md).

For an Entra-protected Azure Marketplace installation, see the [Azure solution template pilot](deploy/azure-marketplace/README.md).

## Runtime Behavior

- A Tailwind-powered dashboard now renders orchestration health, live agent activity, tracked issue distribution, rate limits, leases, and per-issue drill-down from the durable API state.
- GitHub issue normalization now includes linked branch metadata, blocker references, milestone data, and optional PR metadata for prompt rendering and orchestration.
- SQLite persists workflow snapshots, issue cache, runs, run attempts, sessions, retry queue entries, workspace records, event log entries, leases, and dispatch claims for restart recovery and debugging.
- Once GitHub confirms an issue is terminal (`Closed` by default), Symphony waits for its worker to finish, removes its worktree, and deletes its cached details, runs, attempts, sessions, retries, claims, workspace records, and correlated events. Startup and polling also sweep older retained history, including events with only an issue ID. Independent worker heartbeats protect workspaces and history through finalization between polling ticks. Failed removal keeps recovery state for the next tick. Closed issues leave the dashboard and polling set; lifetime token/runtime totals and latest rate limits remain in one issue-free accounting row.
- Dispatch enforces exact active-state matching, per-state concurrency caps, continuation retries, exponential-backoff retries, and the `Todo` blocker rule.
- Reconciliation refreshes issue states and execution-filter eligibility every tick, stops non-active, terminal, or filter-ineligible runs, cleans terminal workspaces for running and retrying issues, and reschedules stalled runs from the last Codex activity timestamp. Removing a configured execution label also stops live continuation turns and successful continuation retries while preserving the open issue, PR, and workspace.
- Codex app-server sessions now support streamed multi-turn execution on a shared thread, permissive auto-approval, structured tool-call failures, and the `github_graphql` client-side tool.
- Runtime state, tracked issue distribution, recent events, lease snapshots, token totals, and latest rate-limit payloads are available through the HTTP API and are derived from persisted orchestrator state. Token totals advance only from absolute Codex usage snapshots, not ordinary per-event `usage` maps.
- Managed pause is stored in SQLite and blocks issue and retry dispatch across restarts. The management API reports active runs, pending retries, and whether a drain is quiescent.
- Opt-in managed dispatch requires a signed, generation-bound lease. Expiry stops new work and cancels active Codex processes independently of the polling interval.

## Build and Test

```powershell
& 'C:\Program Files\dotnet\dotnet.exe' restore Symphony.slnx
& 'C:\Program Files\dotnet\dotnet.exe' build Symphony.slnx
& 'C:\Program Files\dotnet\dotnet.exe' test Symphony.slnx --no-build
```

Opt-in real GitHub integration:

```powershell
$env:SYMPHONY_RUN_REAL_INTEGRATION_TESTS = "1"
$env:GITHUB_TOKEN = "<token>"
& 'C:\Program Files\dotnet\dotnet.exe' test tests/Symphony.Integration.Tests/Symphony.Integration.Tests.csproj --filter RealIntegrationTests
```

## Release Packages

GitHub Actions now provides:

- `ci.yml` for restore/build/test on Windows and Linux for pushes and pull requests
- `release-packages.yml` for versioned multi-platform bundles on published GitHub Releases

Published releases attach self-contained archives for `win-x64`, `win-arm64`, `linux-x64`, `linux-arm64`, `osx-x64`, and `osx-arm64`.

After extracting a release bundle, run `setup-symphony.cmd` on Windows or `setup-symphony.sh` on macOS/Linux to generate an instance-specific configuration and start Symphony on its own loopback URL.

## Running Locally

Set `GITHUB_TOKEN` in the same shell session that will launch the host. With `tracker.api_key: $GITHUB_TOKEN`, Symphony fails fast at startup if that process cannot resolve the variable.

For local development from the repository root, the checked-in launch profile already points the host at the repo `WORKFLOW.md`:

```powershell
& 'C:\Program Files\dotnet\dotnet.exe' run --project src/Symphony.Host
```

If you disable launch profiles or want to pass the workflow path explicitly, use the path relative to `src/Symphony.Host`:

```powershell
& 'C:\Program Files\dotnet\dotnet.exe' run --project src/Symphony.Host -- ../../WORKFLOW.md
```

When the host process starts without an explicit path, the CLI default remains `WORKFLOW.md` in the process working directory.

The default SQLite connection string is `Data Source=./data/symphony.db;...`, so `dotnet run --project src/Symphony.Host` creates the database under `src/Symphony.Host/data/` if it does not already exist.

Open the dashboard at `http://127.0.0.1:<port>/` or the raw health probe at `http://127.0.0.1:<port>/api/v1/health`.

HTTP port precedence is:

- CLI `--port <value>`
- `server.port` in `WORKFLOW.md`
- standard ASP.NET Core URL configuration when neither override is set

When `--port` or `server.port` is used, Symphony binds loopback on `127.0.0.1`.

## Control Room

The small label beneath the Symphony wordmark shows the running host’s release tag or build version.

![Symphony overview showing the host version beneath the wordmark, two running agents and one scheduled retry](docs/images/control-room.png)

**Overview** shows agent capacity, the work queue and recent activity. The **Total tokens** card abbreviates counts from one million upward. Select it to see the full total, input and output counts. **Issues** opens the tracker record, worktree, retries and session history. **Instance** shows coordination leases and storage. Open **Instance → Rates & limits** for recent input and output tokens per minute, lifetime throughput per agent minute and the latest provider quotas. Each reported quota window shows its utilization and reset time when available.

**Codex settings → Model and reasoning** lists the OpenAI models reported by the installed Codex CLI. Choose a model and one of its supported reasoning levels, then select **Apply to draft** and **Save changes**. The selections apply to new Codex sessions. The page also opens `$CODEX_HOME/config.toml` for direct editing and offers **Add MCP server** for HTTPS tools. Codex defaults to the service account’s `.codex` directory.

**Configuration** also opens the active `WORKFLOW.md` (YAML and worker instructions), the host’s `appsettings.json`, and the Marketplace tool catalog. Each editor supports validation, atomic saves and revision conflicts. Switching files preserves unsaved drafts. Leave masked credentials in place to keep their existing values. Workflow changes apply on the next access. Restart Symphony to apply host settings consumed at startup. Environment and command-line overrides keep their normal precedence.

**Live logs** shows the newest 200 matching host and worker records with their local dates and times. Overview and issue timelines show how long ago an event happened using the host’s snapshot clock. **Significant events** is the default. It keeps dispatches, retries, descriptive tool results, warnings and failures visible during bursts of streaming output. Choose **All events** to include message fragments, thread status changes, rate-limit updates, diagnostic records and `item/completed` or `turn/started` entries whose message just repeats the event name.

Use **Issue** on the log page or in the **Log drawer** to follow one exact identifier. For a GitHub issue, enter its number or select it from the suggestions. Turn on **Follow live** to stream matching records while the viewer is open. The browser remembers this choice. **Refresh logs** takes a new snapshot. The full log page also offers search, a level filter and **Export NDJSON**, which downloads all matching retained records in arrival order with available issue, run and session identifiers.

The configuration and logs API accepts connections through the Marketplace operator gateway or the self-managed host’s loopback address. Self-managed browsers must use the instance origin. On Marketplace installations, open **Environments** to register container images and their development checks, select a default image, or connect a published Codex Cloud environment. Workers can page and publish generated lockfiles up to 8 MiB by revision. [Development environments](deploy/azure-marketplace/README.md#development-environments)

## Local Tooling

This repository uses a local `dotnet-ef` tool manifest.

```powershell
& 'C:\Program Files\dotnet\dotnet.exe' tool restore
& 'C:\Program Files\dotnet\dotnet.exe' tool run dotnet-ef migrations list --project src/Symphony.Infrastructure.Persistence.Sqlite --startup-project src/Symphony.Host
```

To rebuild the dashboard CSS after editing the Tailwind source:

```powershell
Set-Location src/Symphony.Host
npm install
npm run build:css
```
