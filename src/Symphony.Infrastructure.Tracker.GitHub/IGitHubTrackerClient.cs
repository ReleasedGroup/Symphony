using Symphony.Core.Abstractions;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Tracker.GitHub;

public interface IGitHubTrackerClient : ITrackerClient
{
    string ITrackerClient.Kind => "github";
    IReadOnlyList<string> ITrackerClient.AuthenticationEnvironmentNames => CredentialNames;
    static IReadOnlyList<string> CredentialNames { get; } =
        ["GITHUB_TOKEN", "GH_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_PAT"];

    Task<GitHubGraphQlExecutionResult> ExecuteGitHubGraphQlAsync(
        TrackerQuery query,
        string graphQlDocument,
        string? variablesJson,
        CancellationToken cancellationToken = default);
}
