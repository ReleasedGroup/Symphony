using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;

namespace Symphony.Infrastructure.Tracker.GitHub;

public sealed record AttachmentListing(IReadOnlyList<GitHubAttachment> Files, IReadOnlyList<int> PullRequests, bool Closed);

public sealed class GitHubAttachmentClient(HttpClient http)
{
    public async Task<AttachmentListing> ListAsync(AttachmentScope scope, string token, int? pull, CancellationToken ct)
    {
        var items = new Dictionary<string, GitHubAttachment>();
        var pulls = new SortedSet<int>();
        var repo = $"repos/{scope.Repository}/";
        static string Field(JsonElement j, string name) =>
            j.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString()! : "";
        void Add(JsonElement item, string source, bool links = false) => GitHubAttachmentLinks.Discover(scope, source,
            Field(item, "body"), Field(item, "body_html"), items, links ? pulls : null);

        var issue = await JsonAsync(new Uri(scope.Api, $"{repo}issues/{scope.Issue}"), token, ct);
        if (issue.TryGetProperty("pull_request", out _))
            throw new AttachmentException(400, "Select the issue assigned to Symphony.");
        var closed = Field(issue, "state") == "closed";
        Add(issue, $"Issue #{scope.Issue}", true);
        await Pages($"issues/{scope.Issue}/comments", item => Add(item, $"Issue comment {item.GetProperty("id")}", true));
        try
        {
            await Pages($"issues/{scope.Issue}/timeline", entry =>
            {
                if (entry.TryGetProperty("source", out var source) && source.ValueKind == JsonValueKind.Object &&
                    source.TryGetProperty("issue", out var related) && related.ValueKind == JsonValueKind.Object &&
                    related.TryGetProperty("pull_request", out _) &&
                    string.Equals(Field(related, "repository_url"), new Uri(scope.Api, repo.TrimEnd('/')).AbsoluteUri, StringComparison.OrdinalIgnoreCase) &&
                    related.TryGetProperty("number", out var number) && number.TryGetInt32(out var n)) pulls.Add(n);
            });
        }
        catch (AttachmentException e) when (e.Status == 403) { /* Issue reads can outlive timeline permissions. */ }
        // GitHub also tracks manually linked and closing PRs independently of conversation references.
        const string query = "query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){issue(number:$number){closedByPullRequestsReferences(first:100,after:$after,includeClosedPrs:true){nodes{number repository{nameWithOwner}} pageInfo{hasNextPage endCursor}}}}}";
        string? cursor = null;
        do
        {
            var parts = scope.Repository.Split('/');
            JsonElement graph;
            try
            {
                graph = await JsonAsync(scope.GraphQl, token, ct, new { query,
                    variables = new { owner = parts[0], name = parts[1], number = scope.Issue, after = cursor } });
            }
            catch (AttachmentException e) when (e.Status == 403) { break; }
            if (!graph.TryGetProperty("data", out var data) || data.ValueKind != JsonValueKind.Object ||
                !data.TryGetProperty("repository", out var repository) || repository.ValueKind != JsonValueKind.Object ||
                !repository.TryGetProperty("issue", out var relatedIssue) || relatedIssue.ValueKind != JsonValueKind.Object ||
                !relatedIssue.TryGetProperty("closedByPullRequestsReferences", out var links) || links.ValueKind != JsonValueKind.Object)
                break; // REST issue and timeline access may be available without GraphQL PR visibility.
            foreach (var node in links.GetProperty("nodes").EnumerateArray())
                if (string.Equals(Field(node.GetProperty("repository"), "nameWithOwner"), scope.Repository, StringComparison.OrdinalIgnoreCase))
                    pulls.Add(node.GetProperty("number").GetInt32());
            var info = links.GetProperty("pageInfo");
            var next = info.GetProperty("hasNextPage").GetBoolean() ? Field(info, "endCursor") : null;
            if (next == cursor && next != null || next == "") throw new AttachmentException(502, "GitHub returned an invalid attachment source cursor.");
            cursor = next;
        } while (cursor != null);

        if (pull is { } pr)
        {
            if (!pulls.Contains(pr)) throw new AttachmentException(404, "This pull request is not linked to the assigned issue.");
            items.Clear();
            var detail = await JsonAsync(new Uri(scope.Api, $"{repo}pulls/{pr}"), token, ct);
            Add(detail, $"Pull request #{pr}");
            await Pages($"issues/{pr}/comments", j => Add(j, $"PR comment {j.GetProperty("id")}"));
            await Pages($"pulls/{pr}/reviews", j => Add(j, $"Review {j.GetProperty("id")}"));
            await Pages($"pulls/{pr}/comments", j => Add(j, $"Review comment {j.GetProperty("id")}"));
        }
        return new(items.Values.ToList(), pulls.ToList(), closed);

        async Task Pages(string path, Action<JsonElement> visit)
        {
            for (int page = 1; ; page++)
            {
                var rows = await JsonAsync(new Uri(scope.Api, $"{repo}{path}?per_page=100&page={page}"), token, ct);
                foreach (var row in rows.EnumerateArray()) visit(row);
                if (rows.GetArrayLength() < 100) return;
            }
        }
    }

    private async Task<JsonElement> JsonAsync(Uri url, string token, CancellationToken ct, object? graph = null)
    {
        using var request = new HttpRequestMessage(graph is null ? HttpMethod.Get : HttpMethod.Post, url);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
        request.Headers.Accept.ParseAdd("application/vnd.github.full+json");
        if (graph != null) request.Content = JsonContent.Create(graph);
        using var response = await SendAsync(request, ct);
        if (!response.IsSuccessStatusCode)
            throw new AttachmentException(response.StatusCode is HttpStatusCode.Forbidden or HttpStatusCode.NotFound ? 403 : 502,
                $"GitHub could not read this attachment source (HTTP {(int)response.StatusCode}). Check repository access and retry.");
        await using var body = await response.Content.ReadAsStreamAsync(ct);
        using var json = await JsonDocument.ParseAsync(body, cancellationToken: ct);
        return json.RootElement.Clone();
    }

    public async Task<HttpResponseMessage> OpenAsync(AttachmentScope scope, GitHubAttachment attachment, string token, CancellationToken ct)
    {
        if (attachment.IsMarkerScreenshot) return await OpenMarkerImageAsync(attachment, ct);
        var canonical = new Uri(attachment.Url);
        var candidates = new[] { attachment.RenderedDownload, canonical }.OfType<Uri>().Distinct();
        int status = 404;
        foreach (var initial in candidates)
        {
            var destination = initial;
            for (int hop = 0; hop < 6; hop++)
            {
                if (!GitHubAttachmentLinks.AllowedTransport(destination, scope)) break;
                // Only a verified upload path on GitHub gets the tracker credential. Storage redirects use their own signature.
                bool authenticated = GitHubAttachmentLinks.SameOrigin(destination, scope.Web);
                if (authenticated && !GitHubAttachmentLinks.UserUpload(destination, scope)) break;
                using var request = new HttpRequestMessage(HttpMethod.Get, destination);
                if (authenticated) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
                var response = await SendAsync(request, ct);
                status = (int)response.StatusCode;
                if (response.StatusCode == HttpStatusCode.OK &&
                    !(authenticated && response.Content.Headers.ContentType?.MediaType == "text/html" && response.Content.Headers.ContentDisposition == null))
                    return response;
                using (response)
                {
                    if (status is 301 or 302 or 303 or 307 or 308 && response.Headers.Location is { } redirect)
                    {
                        destination = new Uri(destination, redirect);
                        continue;
                    }
                    if (status is 429 or >= 500)
                        throw new AttachmentException(503, $"GitHub attachment storage returned HTTP {status}. Retry the download.");
                    break;
                }
            }
        }
        throw new AttachmentException(422, $"GitHub did not supply this attachment (HTTP {status}). An operator can open Issues → #{scope.Issue} → Attachments and upload the original file. Then retry github_download_attachment.");
    }

    private async Task<HttpResponseMessage> OpenMarkerImageAsync(GitHubAttachment attachment, CancellationToken ct)
    {
        int status = 404;
        // Marker wraps the preview in a link to the original. Try only URLs found in this issue or linked PR.
        foreach (var url in attachment.MarkerImages.OrderByDescending(u => u.AbsolutePath.EndsWith("/0", StringComparison.Ordinal))
                     .ThenByDescending(u => u.Query.Length > 0))
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, url);
            var response = await SendAsync(request, ct);
            status = (int)response.StatusCode;
            var extension = response.Content.Headers.ContentType?.MediaType?.ToLowerInvariant() switch
            {
                "image/jpeg" or "image/jpg" => ".jpg",
                "image/png" => ".png",
                "image/gif" => ".gif",
                "image/webp" => ".webp",
                _ => null
            };
            if (response.StatusCode == HttpStatusCode.OK && extension != null)
            {
                response.Content.Headers.ContentDisposition = new ContentDispositionHeaderValue("inline")
                    { FileNameStar = Path.ChangeExtension(attachment.Name, extension) };
                return response;
            }
            response.Dispose();
            if (status == 429) throw new AttachmentException(503, "Marker.io is rate limiting screenshot downloads. Retry later.");
        }
        throw new AttachmentException(status >= 500 ? 503 : 422,
            $"Marker.io did not return a supported screenshot (HTTP {status}). Retry the download or supply the original image from the GitHub issue.");
    }

    private async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        request.Headers.UserAgent.ParseAdd("Symphony-Attachments/1");
        try { return await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct); }
        catch (HttpRequestException) { throw new AttachmentException(502, "The attachment service could not be reached. Retry the request."); }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { throw new AttachmentException(504, "The attachment service timed out."); }
    }
}
