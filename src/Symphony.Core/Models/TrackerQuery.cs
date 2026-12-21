namespace Symphony.Core.Models;

public sealed record TrackerQuery(
    string Endpoint,
    string ApiKey,
    string Owner,
    string Repo,
    IReadOnlyList<string> ActiveStates,
    IReadOnlyList<string> Labels,
    string? Milestone,
    bool IncludePullRequests = true,
    int PageSize = 50)
{
    public string Kind { get; init; } = "github";
    public IReadOnlyDictionary<string, object?> Provider { get; init; } = new Dictionary<string, object?>();
    public IReadOnlyList<string> SecretEnvironmentNames { get; init; } = [];
    public IReadOnlyList<string> TerminalStates { get; init; } = [];
}
