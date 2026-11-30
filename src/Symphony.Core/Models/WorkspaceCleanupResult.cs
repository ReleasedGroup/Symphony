namespace Symphony.Core.Models;

public sealed record WorkspaceCleanupResult(
    string WorkspacePath,
    bool Existed,
    bool RemovedNow)
{
    public string? PreservedReason { get; init; }
    public WorkspaceCleanupReview? Review { get; init; }
}

public sealed record WorkspaceCleanupReview(string Fingerprint, string Evidence, string BaseBranch);
