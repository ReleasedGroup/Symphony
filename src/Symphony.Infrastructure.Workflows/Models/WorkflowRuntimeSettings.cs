namespace Symphony.Infrastructure.Workflows.Models;

public sealed record WorkflowRuntimeSettings(
    WorkflowTrackerSettings Tracker,
    WorkflowPollingSettings Polling,
    WorkflowAgentSettings Agent,
    WorkflowServerSettings Server,
    WorkflowWorkspaceSettings Workspace,
    WorkflowHooksSettings Hooks,
    WorkflowCodexSettings Codex);

public sealed record WorkflowTrackerSettings(
    string Kind,
    string Endpoint,
    [property: System.Text.Json.Serialization.JsonIgnore] string ApiKey,
    string Owner,
    string Repo,
    string? Milestone,
    bool IncludePullRequests,
    IReadOnlyList<string> Labels,
    IReadOnlyList<string> ActiveStates,
    IReadOnlyList<string> TerminalStates)
{
    [System.Text.Json.Serialization.JsonIgnore]
    public ITrackerProfile Profile { get; init; } = GitHubProfile.Instance;
    [System.Text.Json.Serialization.JsonIgnore]
    public IReadOnlyDictionary<string, object?> Provider { get; init; } = new Dictionary<string, object?>();
    public bool Allows(Symphony.Core.Models.NormalizedIssue issue) =>
        issue.IsExecutionEligible(ActiveStates, Labels, TerminalStates);
}

public sealed record WorkflowPollingSettings(int IntervalMs);

public sealed record WorkflowAgentSettings(
    int MaxConcurrentAgents,
    int MaxTurns,
    int MaxRetryBackoffMs,
    IReadOnlyDictionary<string, int> MaxConcurrentAgentsByState);

public sealed record WorkflowServerSettings(int? Port);

public sealed record WorkflowWorkspaceSettings(
    string Root,
    string SharedClonePath,
    string WorktreesRoot,
    string BaseBranch,
    string? RemoteUrl,
    string CleanupMode = "ineligible",
    bool CleanupDryRun = false);

public sealed record WorkflowHooksSettings(
    string? AfterCreate,
    string? BeforeRun,
    string? AfterRun,
    string? BeforeRemove,
    int TimeoutMs);

public sealed record WorkflowCodexSettings(
    string Command,
    int TurnTimeoutMs,
    string ApprovalPolicy,
    string ThreadSandbox,
    string TurnSandboxPolicy,
    int ReadTimeoutMs,
    int StallTimeoutMs);
