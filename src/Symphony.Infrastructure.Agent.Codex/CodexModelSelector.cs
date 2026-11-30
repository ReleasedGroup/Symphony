using System.Text.Json;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed record CodexReasoningOption(string Effort, string? Description);

public sealed record CodexModelOption(string Id, string Model, string DisplayName, bool IsDefault, bool IsHidden,
    string? DefaultReasoningEffort, IReadOnlyList<CodexReasoningOption> ReasoningEfforts);

internal static class CodexModelSelector
{
    internal sealed record Page(IReadOnlyList<CodexModelOption> Models, string? NextCursor);

    public static Page? ParsePage(JsonElement response)
    {
        if (response.ValueKind != JsonValueKind.Object ||
            !response.TryGetProperty("result", out var result) ||
            result.ValueKind != JsonValueKind.Object ||
            !result.TryGetProperty("data", out var data) ||
            data.ValueKind != JsonValueKind.Array)
        {
            return null;
        }

        string? nextCursor = null;
        if (result.TryGetProperty("nextCursor", out var cursor))
        {
            if (cursor.ValueKind is not (JsonValueKind.String or JsonValueKind.Null))
            {
                return null;
            }
            nextCursor = cursor.ValueKind == JsonValueKind.String ? cursor.GetString() : null;
        }

        var models = new List<CodexModelOption>();
        foreach (var item in data.EnumerateArray())
        {
            if (item.ValueKind != JsonValueKind.Object)
            {
                continue;
            }

            var model = StringProperty(item, "model");
            var id = StringProperty(item, "id") ?? model;
            if (!string.IsNullOrWhiteSpace(id))
            {
                models.Add(new CodexModelOption(id, model ?? id, StringProperty(item, "displayName") ?? id,
                    item.TryGetProperty("isDefault", out var isDefault) && isDefault.ValueKind == JsonValueKind.True,
                    item.TryGetProperty("hidden", out var hidden) && hidden.ValueKind == JsonValueKind.True,
                    StringProperty(item, "defaultReasoningEffort"), ReadEfforts(item)));
            }
        }

        return new Page(models, nextCursor);
    }

    public static string? SelectOverride(IReadOnlyList<Page> pages, string? selectedModel)
    {
        if (string.IsNullOrWhiteSpace(selectedModel))
        {
            return null;
        }

        var models = pages.SelectMany(page => page.Models).ToArray();
        if (models.Any(model => model.Id.Equals(selectedModel, StringComparison.OrdinalIgnoreCase) ||
                                model.Model.Equals(selectedModel, StringComparison.OrdinalIgnoreCase)))
        {
            return null;
        }

        return models.FirstOrDefault(model => model.IsDefault && !model.IsHidden)?.Model
            ?? models.FirstOrDefault(model => !model.IsHidden)?.Model;
    }

    private static IReadOnlyList<CodexReasoningOption> ReadEfforts(JsonElement item)
    {
        if (!item.TryGetProperty("supportedReasoningEfforts", out var efforts) || efforts.ValueKind != JsonValueKind.Array)
            return [];
        return efforts.EnumerateArray()
            .Where(e => e.ValueKind == JsonValueKind.Object && !string.IsNullOrWhiteSpace(StringProperty(e, "reasoningEffort")))
            .Select(e => new CodexReasoningOption(StringProperty(e, "reasoningEffort")!, StringProperty(e, "description")))
            .DistinctBy(e => e.Effort).ToArray();
    }

    private static string? StringProperty(JsonElement item, string key) =>
        item.TryGetProperty(key, out var value) && value.ValueKind == JsonValueKind.String ? value.GetString() : null;
}
