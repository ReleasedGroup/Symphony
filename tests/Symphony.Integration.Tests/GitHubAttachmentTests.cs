using System.Net;
using System.Net.Http.Json;
using System.Text;
using System.Text.Json;
using Symphony.Host.Services;
using Symphony.Infrastructure.Tracker.GitHub;

namespace Symphony.Integration.Tests;

[Trait("Spec", "17.5")]
public class GitHubAttachmentTests : IDisposable
{
    private const string FileUrl = "https://github.com/user-attachments/files/12345/export.json";
    private const string AssetUrl = "https://github.com/user-attachments/assets/20202020-1111-4444-bbbb-112233445566";
    private const string Storage = "https://objects.githubusercontent.com/fixture?signature=disposable-signature";
    private readonly string root = Directory.CreateTempSubdirectory().FullName;
    private AttachmentScope Scope(int issue = 7) => AttachmentScope.Create("https://api.github.com/graphql", "Example", "Project", issue, root);
    public void Dispose() => Directory.Delete(root, true);

    private sealed class Source(Func<HttpRequestMessage, HttpResponseMessage> respond) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        { ct.ThrowIfCancellationRequested(); return Task.FromResult(respond(request)); }
    }

    private static HttpResponseMessage Json(object value) => new(HttpStatusCode.OK) { Content = JsonContent.Create(value) };
    private static HttpResponseMessage Fixture(HttpRequestMessage req)
    {
        Assert.Equal("Bearer fixture", req.Headers.Authorization?.ToString());
        var uri = req.RequestUri!;
        var path = uri.AbsolutePath;
        if (path == "/graphql")
            return Json(new { data = new { repository = new { issue = new { closedByPullRequestsReferences = new {
                nodes = new[] { new { number = 10, repository = new { nameWithOwner = "example/project" } } },
                pageInfo = new { hasNextPage = false, endCursor = "" } } } } } });
        if (path.EndsWith("/issues/7"))
            return Json(new { state = "open", body = $"[export]({FileUrl}) ![Photo]({AssetUrl})",
                body_html = $"<a href=\"{FileUrl}\">export</a><a href=\"{AssetUrl}\"><img alt=\"Photo\" src=\"{Storage}\"></a>" });
        if (path.EndsWith("/issues/7/comments"))
        {
            if (uri.Query.EndsWith("page=1"))
                return Json(Enumerable.Range(1, 100).Select(i => new { id = i, body = "", body_html = "" }));
            return Json(new[] { new { id = 101, body = "https://github.com/Example/Project/files/123/report(1).pdf", body_html = "" } });
        }
        if (path.EndsWith("/timeline"))
            return Json(new[] { new { source = new { issue = new { pull_request = new { }, number = 12,
                repository_url = "https://api.github.com/repos/Another/Project" } } } });
        if (path.EndsWith("/pulls/10")) return Json(new { body = FileUrl, body_html = "" });
        if (path.EndsWith("/issues/10/comments")) return Json(new[] { new { id = 200, body = AssetUrl, body_html = "" } });
        if (path.EndsWith("/pulls/10/reviews")) return Json(new[] { new { id = 201, body = "https://github.com/user-attachments/files/200/archive.zip", body_html = "" } });
        if (path.EndsWith("/pulls/10/comments")) return Json(new[] { new { id = 202, body = "https://user-images.githubusercontent.com/123/old.gif", body_html = "" } });
        throw new InvalidOperationException("Unexpected GitHub fixture request.");
    }

    [Fact]
    public async Task ListsAllConversationPagesAndLinkedPrReviewUploads()
    {
        using var http = new HttpClient(new Source(Fixture));
        var client = new GitHubAttachmentClient(http);
        var issue = await client.ListAsync(Scope(), "fixture", null, default);
        Assert.Equal(3, issue.Files.Count);
        Assert.Contains(issue.Files, x => x.Name == "report(1).pdf");
        Assert.Equal([10], issue.PullRequests);
        Assert.DoesNotContain("disposable-signature", JsonSerializer.Serialize(issue));
        var pr = await client.ListAsync(Scope(), "fixture", 10, default);
        Assert.Equal(4, pr.Files.Count);
        Assert.Contains(pr.Files, x => x.Source == "Review 201" && x.Name == "archive.zip");
        Assert.Contains(pr.Files, x => x.Source == "Review comment 202");
        await Assert.ThrowsAsync<AttachmentException>(() => client.ListAsync(Scope(), "fixture", 12, default));
    }

    [Fact]
    public async Task DownloadsOpaqueBytesAndUsesCredentialsOnlyForTheVerifiedGitHubHop()
    {
        var bytes = new byte[11 * 1024 * 1024 + 19];
        Random.Shared.NextBytes(bytes);
        var downloads = 0;
        using var http = new HttpClient(new Source(req =>
        {
            if (req.RequestUri!.AbsoluteUri == FileUrl)
            {
                Assert.Equal("Bearer fixture", req.Headers.Authorization?.ToString());
                downloads++;
                var redirect = new HttpResponseMessage(HttpStatusCode.Found);
                redirect.Headers.Location = new Uri(Storage);
                return redirect;
            }
            if (req.RequestUri.AbsoluteUri == Storage)
            {
                Assert.Null(req.Headers.Authorization);
                return new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(bytes) };
            }
            return Fixture(req);
        }));
        var service = new IssueAttachments(new GitHubAttachmentClient(http));
        var scope = Scope();
        var args = JsonSerializer.SerializeToElement(new { attachment = FileUrl });
        var result = await service.CallAsync(scope, "fixture", "github_download_attachment", args, default);
        Assert.True(result.Success, result.Text);
        using var parsed = JsonDocument.Parse(result.Text);
        var file = parsed.RootElement;
        string id = file.GetProperty("id").GetString()!;
        Assert.Equal(bytes.Length, file.GetProperty("size").GetInt64());
        Assert.Equal(bytes, await File.ReadAllBytesAsync(file.GetProperty("path").GetString()!));
        var tail = JsonSerializer.SerializeToElement(new { id, encoding = "base64", offset = bytes.Length - 10, limit = 10 });
        using var page = JsonDocument.Parse((await service.CallAsync(scope, "fixture", "github_read_attachment", tail, default)).Text);
        Assert.Equal(bytes[^10..], Convert.FromBase64String(page.RootElement.GetProperty("content").GetString()!));
        Assert.Null(page.RootElement.GetProperty("nextOffset").GetString());
        Assert.False((await service.CallAsync(Scope(8), "fixture", "github_read_attachment", tail, default)).Success);
        Assert.True((await service.CallAsync(scope, "fixture", "github_download_attachment", args, default)).Success);
        Assert.Equal(1, downloads);
        IssueAttachmentStore.Cleanup(scope);
        Assert.Null(IssueAttachmentStore.Find(scope, id));
    }

    [Fact]
    public async Task SignedRenderedImagesUseStorageDirectlyAndBlockedDownloadsAcceptAnOperatorOriginal()
    {
        using var http = new HttpClient(new Source(req =>
        {
            if (req.RequestUri!.AbsoluteUri == Storage)
            {
                Assert.Null(req.Headers.Authorization);
                return new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent("GIF89a"u8.ToArray()) };
            }
            if (req.RequestUri.AbsoluteUri == FileUrl) return new HttpResponseMessage(HttpStatusCode.NotFound);
            return Fixture(req);
        }));
        var client = new GitHubAttachmentClient(http);
        var service = new IssueAttachments(client);
        var scope = Scope();
        var files = await client.ListAsync(scope, "fixture", null, default);
        var image = files.Files.Single(x => x.Url == AssetUrl);
        Assert.True((await service.CallAsync(scope, "fixture", "github_download_attachment",
            JsonSerializer.SerializeToElement(new { attachment = image.Id }), default)).Success);
        var rendered = await service.CallAsync(scope, "fixture", "github_read_attachment",
            JsonSerializer.SerializeToElement(new { id = image.Id, encoding = "image" }), default);
        Assert.StartsWith("data:image/gif;base64,", rendered.ImageUrl);
        var file = files.Files.Single(x => x.Url == FileUrl);
        var args = JsonSerializer.SerializeToElement(new { attachment = file.Id });
        var denied = await service.CallAsync(scope, "fixture", "github_download_attachment", args, default);
        Assert.False(denied.Success);
        Assert.Contains("upload the original", denied.Text);
        var data = Encoding.UTF8.GetBytes("xy€z");
        using var upload = new MemoryStream(data);
        var stored = await IssueAttachmentStore.SaveAsync(scope, file, upload, data.Length, "../input.txt", "operator", default);
        Assert.DoesNotContain('/', stored.Name);
        Assert.True((await service.CallAsync(scope, "fixture", "github_download_attachment", args, default)).Success);
        using var page = JsonDocument.Parse((await service.CallAsync(scope, "fixture", "github_read_attachment",
            JsonSerializer.SerializeToElement(new { id = file.Id, limit = 4 }), default)).Text);
        Assert.Equal("xy", page.RootElement.GetProperty("content").GetString());
        Assert.Equal(2, page.RootElement.GetProperty("nextOffset").GetInt32());
        using var other = new MemoryStream("different"u8.ToArray());
        Assert.Equal(409, (await Assert.ThrowsAsync<AttachmentException>(() =>
            IssueAttachmentStore.SaveAsync(scope, file, other, null, file.Name, "operator", default))).Status);
    }

    [Fact]
    public async Task RefusesForeignStorageRedirectsWithoutSendingAnyAdditionalRequest()
    {
        int requests = 0;
        using var http = new HttpClient(new Source(req =>
        {
            Assert.Equal(FileUrl, req.RequestUri!.AbsoluteUri);
            Assert.Equal("Bearer fixture", req.Headers.Authorization?.ToString());
            requests++;
            var redirect = new HttpResponseMessage(HttpStatusCode.Found);
            redirect.Headers.Location = new Uri("https://foreign.example/private");
            return redirect;
        }));
        var attachment = new GitHubAttachment(new string('a', 64), "export.json", FileUrl, "Issue #7");
        var fail = await Assert.ThrowsAsync<AttachmentException>(() => new GitHubAttachmentClient(http).OpenAsync(Scope(), attachment, "fixture", default));
        Assert.Equal(422, fail.Status);
        Assert.Equal(1, requests);
        Assert.DoesNotContain("foreign.example", fail.Message);
    }

    [Fact]
    public async Task AnInterruptedOrOversizedTransferNeverPublishesAPartialFile()
    {
        using var http = new HttpClient(new Source(Fixture));
        var scope = Scope();
        var file = (await new GitHubAttachmentClient(http).ListAsync(scope, "fixture", null, default)).Files.First();
        using var data = new MemoryStream([1, 2]);
        Assert.Equal(413, (await Assert.ThrowsAsync<AttachmentException>(() =>
            IssueAttachmentStore.SaveAsync(scope, file, data, IssueAttachmentStore.MaxBytes + 1, null, "operator", default))).Status);
        Assert.Equal(502, (await Assert.ThrowsAsync<AttachmentException>(() =>
            IssueAttachmentStore.SaveAsync(scope, file, data, 3, null, "github", default))).Status);
        Assert.Null(IssueAttachmentStore.Find(scope, file.Id));
        Assert.Empty(Directory.EnumerateFileSystemEntries(scope.Directory + ".partial"));
    }
}
