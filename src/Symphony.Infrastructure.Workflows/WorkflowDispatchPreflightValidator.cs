using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Infrastructure.Workflows;

/// <summary>
/// Validates the workflow settings required to poll the tracker and launch future agent runs.
/// </summary>
public static class WorkflowDispatchPreflightValidator
{
    /// <summary>
    /// Validates dispatch-critical settings and returns the resolved tracker API key.
    /// </summary>
    public static string ValidateAndResolveApiKey(WorkflowDefinition workflowDefinition)
    {
        ArgumentNullException.ThrowIfNull(workflowDefinition);

        var tracker = workflowDefinition.Runtime.Tracker;
        if (!string.Equals(tracker.Kind, tracker.Profile.Kind, StringComparison.OrdinalIgnoreCase))
            throw new WorkflowLoadException("unsupported_tracker_kind", "Tracker profile does not match tracker.kind.");

        if (string.IsNullOrWhiteSpace(workflowDefinition.Runtime.Codex.Command))
        {
            throw new WorkflowLoadException("invalid_codex_command", "codex.command must be non-empty.");
        }

        return tracker.Profile.ResolveCredential(tracker);
    }
}
