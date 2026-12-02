namespace Symphony.Core.Models;

public sealed record AgentRunRequest(
    string IssueId,
    string IssueIdentifier,
    string IssueTitle,
    string WorkspacePath,
    string Prompt,
    string Command,
    int TimeoutMs,
    int MaxTurns,
    string ApprovalPolicy,
    string ThreadSandbox,
    string TurnSandboxPolicy,
    int ReadTimeoutMs,
    TrackerQuery? TrackerQuery = null,
    bool AllowGitHubGraphQlTool = true,
    bool YieldForMarketplaceMerge = false)
{
    public Func<CancellationToken, Task<WorkspaceBaseRefreshResult>>? RefreshWorkspaceBaseAsync { get; init; }
    public Func<string, System.Text.Json.JsonElement, CancellationToken, Task<AgentAttachmentContent>>? IssueAttachmentsAsync { get; init; }
    public WorkspaceCleanupReview? CleanupReview { get; init; }
}

public sealed record AgentAttachmentContent(string Text, string? ImageUrl = null, bool Success = true);
