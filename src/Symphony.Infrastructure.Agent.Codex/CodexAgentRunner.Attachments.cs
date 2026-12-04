using System.Text.Json;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner
{
    private static readonly object[] AttachmentTools =
    [
        AttachmentTool("github_list_attachments", "List GitHub uploads and embedded Marker.io screenshots on the assigned issue and its comments. For a linked PR, pass its number to list its description, reviews and comments. Follow nextOffset for more files.",
            new { pullRequest = new { type = "integer", minimum = 1 }, offset = new { type = "integer", minimum = 0 } }),
        AttachmentTool("github_download_attachment", "Download a GitHub upload or Marker.io screenshot to this issue's private input directory. Pass a listed ID or the original attachment URL. For a PR upload also pass pullRequest. Returns path, size and SHA-256. Use github_read_attachment with encoding=image to view screenshots. SDK checks can open the downloaded path.",
            new { attachment = new { type = "string" }, pullRequest = new { type = "integer", minimum = 1 } }, "attachment"),
        AttachmentTool("github_read_attachment", "Read an already downloaded file for this issue by ID. Choose text, base64 for binary pages, or image for a supported image. For paged reads, start at zero and follow nextOffset.",
            new { id = new { type = "string" }, encoding = new { type = "string", @enum = new[] { "text", "base64", "image" } },
                offset = new { type = "integer", minimum = 0 }, limit = new { type = "integer", minimum = 4, maximum = 65536 } }, "id")
    ];

    private static object AttachmentTool(string name, string description, object properties, params string[] required) =>
        new { name, description, inputSchema = new { type = "object", properties, required, additionalProperties = false } };

    private static bool AttachmentToolName(string? name) =>
        name is "github_list_attachments" or "github_download_attachment" or "github_read_attachment";

    private static bool AttachmentProtocolEvent(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Object => value.EnumerateObject().Any(p =>
            (p.Name is "tool" or "name" or "toolName" && p.Value.ValueKind == JsonValueKind.String && AttachmentToolName(p.Value.GetString())) ||
            AttachmentProtocolEvent(p.Value)),
        JsonValueKind.Array => value.EnumerateArray().Any(AttachmentProtocolEvent),
        _ => false
    };

    private static async Task<object> ReadIssueAttachmentAsync(AgentRunRequest request, string name, string? input, CancellationToken ct)
    {
        var result = TryParseJson(input ?? "") is JsonElement { ValueKind: JsonValueKind.Object } args
            ? await request.IssueAttachmentsAsync!(name, args, ct)
            : new AgentAttachmentContent("Supply a JSON object for this attachment operation.", Success: false);
        object[] items = result.ImageUrl is null ? [new { type = "inputText", text = result.Text }] :
            [new { type = "inputText", text = result.Text }, new { type = "inputImage", imageUrl = result.ImageUrl }];
        return new { success = result.Success, contentItems = items };
    }
}
