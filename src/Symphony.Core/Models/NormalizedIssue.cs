namespace Symphony.Core.Models;

public sealed record NormalizedIssue(
    string Id,
    string Identifier,
    string Title,
    string? Description,
    int? Priority,
    string State,
    string? BranchName,
    string? Url,
    string? Milestone,
    IReadOnlyList<string> Labels,
    IReadOnlyList<PullRequestRef> PullRequests,
    IReadOnlyList<BlockerRef> BlockedBy,
    DateTimeOffset? CreatedAt,
    DateTimeOffset? UpdatedAt,
    bool Dispatchable = true,
    string? NativeRef = null)
{
    private readonly int? priority = Priority is >= 1 and <= 4 ? Priority : null;
    public int? Priority
    {
        get => priority;
        init => priority = value is >= 1 and <= 4 ? value : null;
    }

    public bool IsExecutionEligible(IReadOnlyList<string> activeStates, IReadOnlyList<string> requiredLabels,
        IReadOnlyList<string> terminalStates) =>
        Dispatchable && IssueStateMatcher.MatchesConfiguredActiveState(State, activeStates) &&
        !terminalStates.Any(state => state.Trim().Equals(State.Trim(), StringComparison.OrdinalIgnoreCase)) &&
        requiredLabels.All(required => !string.IsNullOrWhiteSpace(required) &&
            Labels.Any(label => required.Trim().Equals(label.Trim(), StringComparison.OrdinalIgnoreCase))) &&
        (!State.Trim().Equals("todo", StringComparison.OrdinalIgnoreCase) ||
            BlockedBy.All(blocker => string.IsNullOrWhiteSpace(blocker.State) ||
                terminalStates.Any(state => state.Trim().Equals(blocker.State.Trim(), StringComparison.OrdinalIgnoreCase))));
}
