using Symphony.Core.Models;

namespace Symphony.Core.Abstractions;

public interface ITrackerClient
{
    string Kind { get; }
    IReadOnlyList<string> AuthenticationEnvironmentNames { get; }

    Task<IReadOnlyList<NormalizedIssue>> FetchCandidateIssuesAsync(
        TrackerQuery query,
        CancellationToken cancellationToken = default) =>
        FetchIssuesByStatesAsync(query, query.ActiveStates, cancellationToken);

    Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByStatesAsync(
        TrackerQuery query,
        IReadOnlyList<string> states,
        CancellationToken cancellationToken = default);

    Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByIdsAsync(
        TrackerQuery query,
        IReadOnlyList<string> issueIds,
        CancellationToken cancellationToken = default);
}

public static class TrackerSelection
{
    public static async Task<IReadOnlyList<NormalizedIssue>> RefreshAsync(this ITrackerClient adapter,
        TrackerQuery query, IReadOnlyList<string> ids, CancellationToken cancellationToken)
    {
        if (ids.Count == 0) return [];
        var remaining = ids.ToHashSet(StringComparer.Ordinal);
        var issues = await adapter.FetchIssuesByIdsAsync(query, remaining.ToArray(), cancellationToken);
        foreach (var issue in issues)
        {
            if (string.IsNullOrWhiteSpace(issue.Id) || !remaining.Remove(issue.Id) ||
                string.IsNullOrWhiteSpace(issue.Identifier) || string.IsNullOrWhiteSpace(issue.Title) ||
                string.IsNullOrWhiteSpace(issue.State))
                throw new InvalidDataException("Invalid tracker refresh. Expected a complete, unique snapshot per visible ID.");
        }
        return issues;
    }

    public static ITrackerClient ResolveTracker(this IEnumerable<ITrackerClient> adapters, string kind) =>
        adapters.LastOrDefault(adapter => string.Equals(adapter.Kind, kind, StringComparison.OrdinalIgnoreCase))
        ?? throw new InvalidOperationException($"No tracker adapter registered for '{kind}'.");
}
