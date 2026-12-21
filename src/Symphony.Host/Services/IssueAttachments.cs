using System.Globalization;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Mvc;
using Symphony.Core.Models;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Workflows;

namespace Symphony.Host.Services;

internal sealed class IssueAttachments(GitHubAttachmentClient github)
{
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    internal static void Cleanup(Symphony.Infrastructure.Workflows.Models.WorkflowRuntimeSettings settings, string identifier)
    {
        var tracker = settings.Tracker;
        if (tracker.Kind == "github" && IssueNumber(identifier, out var number) &&
            AttachmentScope.ForIssue(tracker.Endpoint, tracker.Owner, tracker.Repo, number, settings.Workspace.Root) is { } scope)
            IssueAttachmentStore.Cleanup(scope);
    }

    internal static bool IssueNumber(string identifier, out int number) =>
        int.TryParse(identifier.TrimStart('#'), NumberStyles.None, CultureInfo.InvariantCulture, out number) && number > 0;

    private static GitHubAttachment Select(AttachmentListing listing, string? id)
    {
        var key = Uri.TryCreate(id, UriKind.Absolute, out var uri) && uri.Scheme is "https" or "http" ? GitHubAttachment.IdForUrl(uri) : id;
        return listing.Files.FirstOrDefault(file => file.Id == key)
            ?? throw new AttachmentException(404, "This attachment was not found in the selected issue or linked pull request. List its attachments again.");
    }

    private static object Describe(AttachmentScope scope, GitHubAttachment file, int? pullRequest) =>
        new { file.Id, file.Name, file.Url, file.Source,
            openUrl = file.IsMarkerScreenshot ? new Uri(scope.Web, $"{scope.Repository}/" +
                (pullRequest is { } pr ? $"pull/{pr}" : $"issues/{scope.Issue}")).AbsoluteUri : file.Url,
            saved = IssueAttachmentStore.Find(scope, file.Id) };

    private async Task<StoredAttachment> DownloadAsync(AttachmentScope scope, string token, GitHubAttachment file, CancellationToken ct)
    {
        if (IssueAttachmentStore.Find(scope, file.Id) is { } existing) return existing;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromMinutes(10));
        try
        {
            using var response = await github.OpenAsync(scope, file, token, deadline.Token);
            await using var stream = await response.Content.ReadAsStreamAsync(deadline.Token);
            var disposition = response.Content.Headers.ContentDisposition;
            return await IssueAttachmentStore.SaveAsync(scope, file, stream, response.Content.Headers.ContentLength,
                disposition?.FileNameStar ?? disposition?.FileName, file.IsMarkerScreenshot ? "marker.io" : "github", deadline.Token);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { throw new AttachmentException(504, "The attachment transfer timed out. Retry the download."); }
    }

    internal async Task<AgentAttachmentContent> CallAsync(AttachmentScope scope, string token, string tool, JsonElement args, CancellationToken ct)
    {
        try { return await ReadOrDownloadAsync(scope, token, tool, args, ct); }
        catch (AttachmentException e) { return new(e.Message, Success: false); }
        catch (Exception e) when (e is IOException or HttpRequestException or UnauthorizedAccessException or JsonException or InvalidOperationException)
        { return new("Symphony could not read the attachment source or file. Retry the operation.", Success: false); }
    }

    private async Task<AgentAttachmentContent> ReadOrDownloadAsync(AttachmentScope scope, string token, string tool, JsonElement args, CancellationToken ct)
    {
        static AgentAttachmentContent Result(object value) => new(JsonSerializer.Serialize(value, Json));
        static string? String(JsonElement args, string key) => !args.TryGetProperty(key, out var v) ? null :
            v.ValueKind == JsonValueKind.String ? v.GetString() : throw new AttachmentException(400, $"Supply a string for {key}.");
        static int Int(JsonElement args, string key, int fallback, int min, int max) => !args.TryGetProperty(key, out var value)
            ? fallback : value.ValueKind == JsonValueKind.Number && value.TryGetInt32(out var n) && n >= min && n <= max
            ? n : throw new AttachmentException(400, $"Supply a valid {key}.");

        if (tool == "github_read_attachment")
        {
            var file = IssueAttachmentStore.Find(scope, String(args, "id") ?? "") ??
                throw new AttachmentException(404, "Download the attachment first using github_download_attachment.");
            var path = IssueAttachmentStore.FilePath(scope, file);
            await using var stream = File.OpenRead(path);
            var format = String(args, "encoding") ?? "text";
            if (format == "image")
            {
                if (file.Size > 10 * 1024 * 1024) throw new AttachmentException(400, "Use the downloaded file or base64 pages for images over 10 MiB.");
                var content = new byte[file.Size];
                await stream.ReadExactlyAsync(content, ct);
                string mime = content.AsSpan().StartsWith(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }) ? "image/png" :
                    content.AsSpan().StartsWith(new byte[] { 255, 216, 255 }) ? "image/jpeg" :
                    content.AsSpan().StartsWith("GIF87a"u8) || content.AsSpan().StartsWith("GIF89a"u8) ? "image/gif" :
                    content.Length >= 12 && content.AsSpan().StartsWith("RIFF"u8) && content.AsSpan(8).StartsWith("WEBP"u8) ? "image/webp" :
                    throw new AttachmentException(400, "Use base64 pages or the downloaded file for this image format.");
                return new(file.Name, $"data:{mime};base64,{Convert.ToBase64String(content)}");
            }
            if (format is not ("text" or "base64")) throw new AttachmentException(400, "Choose text, base64 or image.");
            int offset = Int(args, "offset", 0, 0, (int)file.Size), limit = Int(args, "limit", 16384, 4, 65536);
            stream.Position = offset;
            int count = (int)Math.Min(file.Size - offset, limit);
            var bytes = new byte[count + (offset + count < file.Size ? 1 : 0)];
            await stream.ReadExactlyAsync(bytes, ct);
            if (format == "text" && bytes.Length > count)
                while (count > 0 && (bytes[count] & 0xc0) == 0x80) count--;
            string contentPage;
            try { contentPage = format == "base64" ? Convert.ToBase64String(bytes, 0, count) : new UTF8Encoding(false, true).GetString(bytes, 0, count); }
            catch (DecoderFallbackException) { throw new AttachmentException(400, "The requested range is not UTF-8 text. Read binary data using base64."); }
            if (count == 0 && offset < file.Size) throw new AttachmentException(400, "Use base64 for this byte range.");
            return Result(new { file.Id, file.Sha256, file.Size, encoding = format, content = contentPage,
                nextOffset = offset + count < file.Size ? offset + count : (int?)null });
        }

        int pr = Int(args, "pullRequest", 0, 1, int.MaxValue);
        var listing = await github.ListAsync(scope, token, pr == 0 ? null : pr, ct);
        if (tool == "github_list_attachments")
        {
            int offset = Int(args, "offset", 0, 0, listing.Files.Count);
            return Result(new { attachments = listing.Files.Skip(offset).Take(50).Select(f => Describe(scope, f, pr == 0 ? null : pr)),
                listing.PullRequests, nextOffset = offset + 50 < listing.Files.Count ? offset + 50 : (int?)null });
        }
        var selected = Select(listing, String(args, "attachment"));
        var saved = await DownloadAsync(scope, token, selected, ct);
        return Result(new { saved.Id, saved.Name, saved.Size, saved.Sha256, saved.Origin, path = IssueAttachmentStore.FilePath(scope, saved) });
    }

    internal static void Map(WebApplication app)
    {
        var group = app.MapGroup("/api/v1/config/issue-attachments/{number:int:min(1)}").AddEndpointFilter(OperatorAccess.Filter);
        group.MapGet("", (int number, int? pullRequest, HttpContext ctx) => Run(number, pullRequest, ctx, "list"));
        group.MapPost("/{id}/download", (int number, int? pullRequest, string id, HttpContext ctx) => Run(number, pullRequest, ctx, "download", id));
        group.MapPut("/{id}", (int number, int? pullRequest, string id, HttpContext ctx) => Run(number, pullRequest, ctx, "upload", id))
            .WithMetadata(new RequestSizeLimitAttribute(IssueAttachmentStore.MaxBytes));
        group.MapDelete("/{id}", (int number, int? pullRequest, string id, HttpContext ctx) => Run(number, pullRequest, ctx, "remove", id));
    }

    private static async Task<IResult> Run(int number, int? pullRequest, HttpContext ctx, string action, string? id = null)
    {
        static IResult Fail(int code, string text) => Results.Json(new { error = new { message = text } }, statusCode: code);
        var ct = ctx.RequestAborted;
        try
        {
            var workflow = await ctx.RequestServices.GetRequiredService<IWorkflowDefinitionProvider>().GetCurrentAsync(ct);
            var options = workflow.Runtime.Tracker;
            if (options.Kind != "github") return Fail(404, "Attachments require the GitHub adapter.");
            var token = WorkflowDispatchPreflightValidator.ValidateAndResolveApiKey(workflow);
            var scope = AttachmentScope.Create(options.Endpoint, options.Owner, options.Repo, number, workflow.Runtime.Workspace.Root);
            var service = ctx.RequestServices.GetRequiredService<IssueAttachments>();
            var listing = await service.CatalogAsync(scope, token, pullRequest, ct);
            if (action == "list") return Results.Ok(new { attachments = listing.Files.Select(f => Describe(scope, f, pullRequest)), listing.PullRequests, listing.Closed });
            var file = Select(listing, id);
            if (action == "remove") { IssueAttachmentStore.Remove(scope, file.Id); return Results.NoContent(); }
            if (listing.Closed) return Fail(409, "Reopen the issue before storing an attachment for its worker.");
            if (action == "download") return Results.Ok(await service.DownloadAsync(scope, token, file, ct));
            if (ctx.Request.ContentType != "application/octet-stream") return Fail(415, "Upload the original file as binary data.");
            var upload = await IssueAttachmentStore.SaveAsync(scope, file, ctx.Request.Body, ctx.Request.ContentLength,
                ctx.Request.Query["filename"].ToString(), "operator", ct);
            return Results.Ok(upload);
        }
        catch (AttachmentException e) { return Fail(e.Status, e.Message); }
        catch (BadHttpRequestException e) when (e.StatusCode == 413) { return Fail(413, "The upload exceeds the 100 MiB attachment limit."); }
        catch (Exception e) when (e is IOException or HttpRequestException or InvalidOperationException or JsonException or UnauthorizedAccessException)
        { return Fail(503, "Symphony could not read the attachment source or store the file. Retry the operation."); }
    }

    private Task<AttachmentListing> CatalogAsync(AttachmentScope scope, string token, int? pr, CancellationToken ct) => github.ListAsync(scope, token, pr, ct);
}
