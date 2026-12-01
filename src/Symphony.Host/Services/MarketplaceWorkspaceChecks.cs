using System.Collections.Concurrent;
using System.Text.Json;
using Symphony.Core.Models;

namespace Symphony.Host.Services;

// Codex emits item/started and item/completed, while its MCP client reports no intermediate
// app-server events during a repository test. The VM broker enforces this same total deadline.
internal sealed class MarketplaceWorkspaceChecks
{
    private readonly ConcurrentDictionary<string, DateTimeOffset> deadlines = new();

    public bool IsPending(DateTimeOffset nowUtc) => deadlines.Values.Any(deadline => deadline > nowUtc);

    public void Observe(AgentRunUpdate update)
    {
        if (update.EventType is "turn_completed" or "turn_failed" or "turn_cancelled")
        {
            deadlines.Clear();
            return;
        }

        if (update.EventType is not ("item/started" or "item/completed") || update.DataJson is null)
        {
            return;
        }

        using var message = JsonDocument.Parse(update.DataJson);
        if (!message.RootElement.TryGetProperty("params", out var parameters) || parameters.ValueKind != JsonValueKind.Object ||
            !parameters.TryGetProperty("item", out var item) || item.ValueKind != JsonValueKind.Object ||
            Field(item, "type") != "mcpToolCall" || Field(item, "server") != "symphony_workspace" ||
            Field(item, "tool") != "run_check" || Field(item, "id") is not { Length: > 0 } id)
        {
            return;
        }

        if (update.EventType == "item/completed")
        {
            deadlines.TryRemove(id, out _);
        }
        else if (item.TryGetProperty("arguments", out var arguments) && arguments.ValueKind == JsonValueKind.Object &&
                 Field(arguments, "check") is "dotnet_test" or "dotnet_build" or "playwright_test" or
                     "npm_script" or "npm_lock" or "php_lint" or "php_test" or "composer_validate" or "python_tests" or "environment_check")
        {
            deadlines.TryAdd(id, update.Timestamp.AddMinutes(15));
        }
    }

    private static string? Field(JsonElement item, string name) =>
        item.TryGetProperty(name, out var field) && field.ValueKind == JsonValueKind.String ? field.GetString() : null;
}
