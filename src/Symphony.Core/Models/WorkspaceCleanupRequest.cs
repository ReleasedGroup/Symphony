namespace Symphony.Core.Models;

public sealed record WorkspaceCleanupRequest(
    string IssueIdentifier,
    string WorkspaceRoot,
    string SharedClonePath,
    string WorktreesRoot,
    string? BeforeRemoveHook,
    int HookTimeoutMs)
{
    public string? BaseBranch { get; init; }
    public string? ReviewedFingerprint { get; init; }
    public bool InspectOnly { get; init; }
}
