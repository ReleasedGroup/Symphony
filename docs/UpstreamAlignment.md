# Symphony and OpenAI Draft v1

Released implements the [local service specification](../SPEC.md). This review pins
[OpenAI Symphony Draft v1](https://github.com/openai/symphony/blob/8001b52e3062495a16e520e4ceaf8f9de868c4d0/SPEC.md)
at `8001b52e3062495a16e520e4ceaf8f9de868c4d0`. The baseline covers the upstream
§18.1 checklist. **Verified** means the named behavior has implementation and passing
automated coverage. **Different** identifies a Released policy or default.
**Pending** identifies evidence still needed. This is a requirement-by-requirement
assessment, with no blanket claim of parity.

## Core requirements and §17 evidence

Test names below refer to [the integration suite](../tests/Symphony.Integration.Tests).
The section numbers in the last column refer to the upstream test profiles.

| §18.1 requirement | Status | Released implementation and evidence |
| --- | --- | --- |
| Explicit or current-directory workflow path | Verified | WorkflowPathResolver and HostLifecycleTests cover both CLI paths and startup errors (§17.7). |
| YAML front matter and prompt split | Verified | WorkflowLoader and WorkflowLoaderTests cover delimiters, conversion and errors (§17.1). |
| Typed settings, defaults and dollar references | Different | WorkflowLoader, WorkflowDispatchPreflightValidator and WorkflowLoaderTests cover environment and path resolution. Released uses five workers, 600000 ms polling and ./workspaces by default (§17.1). |
| Dynamic reload and reapplication | Verified | WorkflowDefinitionProvider and WorkflowLoaderTests exercise revisions, prompt updates and last-good settings (§17.1). |
| Poll loop and single scheduling authority | Different | OrchestrationTickService uses a SQLite poll lease, claims and per-attempt heartbeats across instances. CoordinationStoreTests and OrchestrationTickServiceTests cover contention and recovery (§17.4). |
| State lists and ID refresh | Verified | ITrackerClient, GitHubTrackerClientTests and TrackerParityTests exercise provider settings, scoped IDs, routing, bad records and a second in-memory board (§17.3–4). |
| Safe, collision-resistant workspaces | Verified | WorkspacePathSafety and WorkspaceManagerTests exercise colliding identifiers, containment, links, retries and cleanup isolation (§17.2). |
| Four lifecycle hooks | Verified | IssueExecutionCoordinator, GitWorktreeWorkspaceManager, WorkspaceHookRunnerTests and WorkspaceManagerTests cover hook execution and removal safeguards (§17.2). |
| Hook timeout of 60000 ms | Verified | WorkflowLoader and WorkspaceHookRunnerTests cover the default and bounded execution (§17.1–2). |
| App-server framing and process | Verified | CodexAgentRunnerTests and WorkerBoundaryTests exercise JSON lines, partial lines, startup, cancellation, silence and stderr isolation (§17.5). |
| Configurable codex app-server command | Verified | WorkflowLoaderTests and CodexAgentRunnerTests cover default and overridden commands. Legacy shell mode retains a total deadline (§17.1, §17.5). |
| Strict issue and attempt template | Verified | WorkflowPromptRendererTests and TrackerParityTests cover strict Scriban rendering and native references (§17.1). |
| Failure backoff and successful continuation | Verified | IssueExecutionCoordinator and OrchestrationTickServiceTests cover retry types, persistence, filter loss and dispatch ordering (§17.4). |
| Configurable five-minute retry cap | Verified | WorkflowLoader, IssueExecutionCoordinator and retry tests exercise configured backoff (§17.1, §17.4). |
| Stop terminal or inactive work | Different | OrchestrationTickServiceTests cover current routing, failed refresh and cancellation. Released allows reviewed cleanup of ineligible work. Set workspace.cleanup.mode to terminal to retain inactive work (§17.4). |
| Startup and transition cleanup | Different | OrchestrationTickServiceCleanupTests cover both triggers. Cleanup checks claims, worker liveness, ownership and local changes. Unsafe removals are deferred (§17.2, §17.4). |
| Correlated structured logs | Pending | EventLogEntity and RuntimeStateService carry issue ID, identifier and session ID. ApiSmokeTests exercise the API. Exhaustive correlation across external log sinks remains unverified (§17.6). |
| Operator observability | Verified | RuntimeStateService, ApiSmokeTests and DashboardEventPresentationTests cover durable events, summaries and operator status (§17.6). |

## Scope and operational choices

- [#79](https://github.com/ReleasedGroup/Symphony/issues/79) separates scheduler reads from
  provider tools. Register an ITrackerProfile and a scoped ITrackerClient under the same
  kind. The profile supplies defaults, provider parsing, credential resolution and secret
  references. The client owns authentication aliases, scope, paging and normalized results.
  GitHub is the shipped profile. Its optional GraphQL and attachment tools run on the host.
  A second production adapter, generic write API and SSH deployment are outside this baseline.
- [#80](https://github.com/ReleasedGroup/Symphony/issues/80) covers child credential isolation.
  WorkerBoundaryTests use synthetic values. An environment filter cannot protect a token
  written into a readable file. See the [workflow reference](WorkflowReference.md).
- [#81](https://github.com/ReleasedGroup/Symphony/issues/81) keeps a shared clone and linked Git
  worktrees. Read the [upgrade procedure](WorkflowReference.md#existing-worktrees-on-upgrade)
  before moving work. Legacy paths are outside the new key namespace.
- [#82](https://github.com/ReleasedGroup/Symphony/issues/82) distinguishes idle stdout, startup
  request waits, shell deadlines and orchestrator stalls.
- [#83](https://github.com/ReleasedGroup/Symphony/issues/83) tracks this baseline. Real provider
  and installed-Codex tests (§17.8) are opt-in. Skips do not establish operational readiness.

## Review later upstream changes

Run these read-only commands in Bash with GitHub CLI access. Capture the resolved head
in the next review so the comparison remains reproducible even if main moves.

```bash
base=8001b52e3062495a16e520e4ceaf8f9de868c4d0
head=$(gh api repos/openai/symphony/commits/main --jq .sha)
printf '%s\n' "$head"
spec_at() {
  gh api -H 'Accept: application/vnd.github.raw+json' "repos/openai/symphony/contents/SPEC.md?ref=$1"
}
diff -u <(spec_at "$base") <(spec_at "$head")
```

Check both reads for errors. A diff exit status of 1 indicates changed lines.
Review the changed sections against the local contract, update this table and rerun
`dotnet test Symphony.slnx -c Release` and the Marketplace suite with
`(cd deploy/azure-marketplace && python3 -m unittest)` before advancing the pin.
