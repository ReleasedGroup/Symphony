using System.Text.Json;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner
{
    private static readonly object WorkspaceRefreshBaseTool = new
    {
        name = "workspace_refresh_base",
        description = "Fetch the configured base and fast-forward this issue's assigned worktree if possible. " +
                      "Use when a dependency has merged but its files are missing locally.",
        inputSchema = new { type = "object", properties = new { }, additionalProperties = false }
    };

    private static async Task<object> RefreshWorkspaceBaseAsync(
        Func<CancellationToken, Task<WorkspaceBaseRefreshResult>> refresh, string? input, CancellationToken token)
    {
        static object Response(bool success, string text) =>
            new { success, contentItems = new[] { new { type = "inputText", text } } };

        if (TryParseJson(input ?? "") is not JsonElement { ValueKind: JsonValueKind.Object } args || args.EnumerateObject().Any())
            return Response(false, "workspace_refresh_base takes an empty object. The host selects the assigned worktree and configured base.");
        try
        {
            var result = await refresh(token);
            return Response(result.Succeeded, result.Message);
        }
        catch (Exception ex) when (ex is IOException or InvalidOperationException or UnauthorizedAccessException)
        {
            // Git fetch diagnostics may include the configured remote or credential helper output.
            return Response(false, "The host could not fetch or verify the configured base for this worktree. Retry the refresh.");
        }
    }
}
