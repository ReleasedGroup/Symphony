using System.Text.Json;
using System.Security.Cryptography;
using System.Text;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner
{
    internal static string CreateCleanupGrant(AgentRunRequest request, DateTimeOffset now)
    {
        var query = request.TrackerQuery!;
        var expiry = now.AddMilliseconds(request.TimeoutMs).ToUnixTimeSeconds();
        var payload = string.Join('\n', "symphony-cleanup-v1", $"{query.Owner}/{query.Repo}", request.CleanupReview!.BaseBranch,
            WorkspacePathSafety.SanitizeIssueIdentifier(request.IssueIdentifier), expiry.ToString(System.Globalization.CultureInfo.InvariantCulture));
        var mac = HMACSHA256.HashData(Encoding.UTF8.GetBytes(query.ApiKey), Encoding.UTF8.GetBytes(payload));
        return $"{expiry}.{Convert.ToHexStringLower(mac)}";
    }

    private static readonly object CleanupEvidenceTool = new
    {
        type = "function",
        name = "workspace_cleanup_evidence",
        description = "Read the next page of this issue's captured Git changes. Start at offset 0.",
        inputSchema = new
        {
            type = "object", properties = new { offset = new { type = "integer", minimum = 0 } },
            required = new[] { "offset" }, additionalProperties = false
        }
    };

    private static readonly object CleanupAnswerSchema = new
    {
        type = "object",
        properties = new
        {
            outcome = new { type = "string", @enum = new[] { "merged", "discard", "pending" } },
            reason = new { type = "string" },
            pullRequest = new { type = new[] { "integer", "null" } }
        },
        required = new[] { "outcome", "reason", "pullRequest" },
        additionalProperties = false
    };

    private static object ReadCleanupEvidence(WorkspaceCleanupReview review, string? input)
    {
        var args = TryParseJson(input ?? "");
        if (args is not JsonElement { ValueKind: JsonValueKind.Object } obj || !obj.TryGetProperty("offset", out var value) ||
            value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out var offset) || offset < 0 || offset > review.Evidence.Length)
            return new { success = false, contentItems = new[] { new { type = "inputText", text = "Supply a valid evidence offset." } } };
        var length = Math.Min(12_000, review.Evidence.Length - offset);
        var next = offset + length;
        var page = JsonSerializer.Serialize(new { text = review.Evidence.Substring(offset, length), nextOffset = next < review.Evidence.Length ? next : (int?)null });
        return new { success = true, contentItems = new[] { new { type = "inputText", text = page } } };
    }
}
