namespace Symphony.Core.Models;

public sealed record WorkspacePreparationResult(
    string WorkspacePath,
    string BranchName,
    bool CreatedNow)
{
    public WorkspaceBaseRefreshResult? BaseRefresh { get; init; }
}

public sealed record WorkspaceBaseRefreshResult(bool Succeeded, string Message);
