using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Infrastructure.Workflows;

public interface ITrackerProfile
{
    string Kind { get; }
    IReadOnlyList<string> ActiveStates => [];
    IReadOnlyList<string> TerminalStates => [];
    WorkflowTrackerSettings Read(Dictionary<string, object?> provider, Dictionary<string, object?> legacy);
    string ResolveCredential(WorkflowTrackerSettings tracker);
    string? DefaultRemote(WorkflowTrackerSettings tracker) => null;
    IEnumerable<string> SecretReferences(WorkflowTrackerSettings tracker) => [tracker.ApiKey];
}
