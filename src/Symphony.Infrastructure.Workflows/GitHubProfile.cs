using Symphony.Infrastructure.Workflows.Models;
using static Symphony.Infrastructure.Workflows.WorkflowLoader;

namespace Symphony.Infrastructure.Workflows;

internal sealed class GitHubProfile : ITrackerProfile
{
    public static readonly GitHubProfile Instance = new();
    public string Kind => "github";
    public IReadOnlyList<string> ActiveStates => ["Open", "In Progress"];
    public IReadOnlyList<string> TerminalStates => ["Closed"];

    public WorkflowTrackerSettings Read(Dictionary<string, object?> provider, Dictionary<string, object?> legacy)
    {
        var options = new Dictionary<string, object?>(legacy, StringComparer.OrdinalIgnoreCase);
        foreach (var (key, value) in provider) options[key] = value;
        return new(Kind,
            GetOptionalString(options, "endpoint") ?? "https://api.github.com/graphql",
            GetRequiredString(options, "api_key", "missing_tracker_api_key"),
            GetRequiredString(options, "owner", "missing_tracker_owner"),
            GetRequiredString(options, "repo", "missing_tracker_repo"),
            GetOptionalStringOrNumber(options, "milestone"),
            GetOptionalBoolean(options, "include_pull_requests", defaultValue: true),
            GetStringList(options, "labels", []), ActiveStates, TerminalStates);
    }

    public string DefaultRemote(WorkflowTrackerSettings tracker) =>
        $"https://github.com/{tracker.Owner}/{tracker.Repo}.git";

    public string ResolveCredential(WorkflowTrackerSettings tracker)
    {
        var apiKey = WorkflowValueResolver.ResolveApiKey(tracker.ApiKey);
        if (string.IsNullOrWhiteSpace(apiKey))
        {
            throw new WorkflowLoadException(
                "missing_tracker_api_key",
                "tracker.api_key is required after environment resolution.");
        }

        if (string.IsNullOrWhiteSpace(tracker.Owner))
        {
            throw new WorkflowLoadException("missing_tracker_owner", "tracker.owner is required.");
        }

        if (string.IsNullOrWhiteSpace(tracker.Repo))
        {
            throw new WorkflowLoadException("missing_tracker_repo", "tracker.repo is required.");
        }

        return apiKey;
    }
}
