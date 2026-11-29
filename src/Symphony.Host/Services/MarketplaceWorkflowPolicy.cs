using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

internal sealed partial class MarketplaceWorkflowPolicy(WorkflowDefinition installed)
{
    private readonly JsonNode lockedConfig = GetLockedConfig(installed);

    internal void Validate(WorkflowDefinition workflow)
    {
        if (!JsonNode.DeepEquals(lockedConfig, GetLockedConfig(workflow)))
            throw new WorkflowLoadException("marketplace_locked_fields",
                "The deployment owns the GitHub repository and credential, workspace paths and base branch, shell hooks, HTTP binding and isolated worker command and sandbox.");

        ValidateSettings(workflow);
    }

    internal static void ValidateSettings(WorkflowDefinition workflow)
    {
        var labels = workflow.Runtime.Tracker.Labels;
        if (labels.Count is < 1 or > 10 || !labels.Contains("symphony-approved", StringComparer.Ordinal) ||
            labels.Distinct(StringComparer.Ordinal).Count() != labels.Count || labels.Any(label => !LabelPattern().IsMatch(label)))
            throw new WorkflowLoadException("marketplace_invalid_labels",
                "Supply one to ten distinct execution labels, including symphony-approved. Each label must start with a letter or digit and contain up to 50 characters.");

        if (workflow.Runtime.Polling.IntervalMs is < 30_000 or > 3_600_000 || workflow.Runtime.Agent.MaxConcurrentAgents is < 1 or > 5)
            throw new WorkflowLoadException("marketplace_invalid_limits",
                "Use a polling interval of 30000 to 3600000 milliseconds and one to five concurrent agents.");

        if (string.IsNullOrWhiteSpace(workflow.PromptTemplate))
            throw new WorkflowLoadException("marketplace_missing_instructions", "Workflow instructions are required.");
    }

    // Compare all front matter, including unknown fields. Any new execution setting stays
    // pinned to the read-only installation record until explicitly made editable here.
    private static JsonNode GetLockedConfig(WorkflowDefinition workflow)
    {
        var config = JsonSerializer.SerializeToNode(workflow.Config)!.AsObject();
        RemoveSettings("tracker", "labels", "milestone", "include_pull_requests", "active_states", "terminal_states");
        RemoveSettings("polling", "interval_ms");
        RemoveSettings("agent", "max_concurrent_agents", "max_turns", "max_retry_backoff_ms", "max_concurrent_agents_by_state");
        RemoveSettings("workspace", "cleanup");
        RemoveSettings("hooks", "timeout_ms");
        RemoveSettings("codex", "turn_timeout_ms", "timeout_ms", "read_timeout_ms", "stall_timeout_ms");

        void RemoveSettings(string group, params string[] names)
        {
            if (config[group] is not JsonObject section) return;
            foreach (var name in names) section.Remove(name);
            if (section.Count == 0) config.Remove(group);
        }
        return config;
    }

    [GeneratedRegex(@"\A[A-Za-z0-9][_A-Za-z0-9 .:\-]{0,49}\z")]
    private static partial Regex LabelPattern();
}
