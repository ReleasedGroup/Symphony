using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace Symphony.Infrastructure.Tracker.GitHub;

public sealed class AttachmentException(int status, string message) : Exception(message)
{
    public int Status { get; } = status;
}

public sealed record AttachmentScope(Uri Web, Uri Api, Uri GraphQl, string Repository, int Issue, string Directory)
{
    public static AttachmentScope? ForIssue(string endpoint, string owner, string repo, int number, string root)
    {
        try { return Create(endpoint, owner, repo, number, root); }
        catch (AttachmentException) { return null; }
    }

    public static AttachmentScope Create(string endpoint, string owner, string repo, int issue, string workspaceRoot)
    {
        if (issue <= 0 || !Uri.TryCreate(endpoint, UriKind.Absolute, out var gql) ||
            (gql.Scheme != "https" && !(gql.Scheme == "http" && gql.IsLoopback)) ||
            gql.UserInfo.Length != 0 || gql.Query.Length != 0 || gql.Fragment.Length != 0 ||
            !Regex.IsMatch(owner, @"\A[\w.-]+\z") || !Regex.IsMatch(repo, @"\A[\w.-]+\z") ||
            owner is "." or ".." || repo is "." or "..")
            throw new AttachmentException(400, "The issue or GitHub repository configuration is invalid.");
        var cloud = gql.Host.Equals("api.github.com", StringComparison.OrdinalIgnoreCase);
        var web = new Uri(cloud ? "https://github.com/" : gql.GetLeftPart(UriPartial.Authority) + "/");
        var api = new Uri(cloud ? "https://api.github.com/" : gql.GetLeftPart(UriPartial.Authority) +
            (gql.AbsolutePath.StartsWith("/api/", StringComparison.Ordinal) ? "/api/v3/" : "/"));
        string repository = $"{owner}/{repo}";
        var space = GitHubAttachmentLinks.Hash(web.AbsoluteUri + repository.ToLowerInvariant());
        return new(web, api, gql, repository, issue, Path.Combine(Path.GetFullPath(workspaceRoot),
            "issue-attachments", space, issue.ToString(System.Globalization.CultureInfo.InvariantCulture)));
    }
}

public sealed record GitHubAttachment(string Id, string Name, string Url, string Source)
{
    internal Uri? RenderedDownload { get; set; }
    internal HashSet<Uri> MarkerImages { get; } = [];
    public bool IsMarkerScreenshot => MarkerImages.Count > 0;

    public static string IdForUrl(Uri uri)
    {
        var path = uri.GetLeftPart(UriPartial.Path);
        return GitHubAttachmentLinks.Hash(GitHubAttachmentLinks.MarkerScreenshot(uri) ? path[..path.LastIndexOf('/')] : path);
    }
}

internal static partial class GitHubAttachmentLinks
{
    internal static string Hash(string text) => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(text)));
    internal static bool SameOrigin(Uri a, Uri b) => a.Scheme == b.Scheme && a.IdnHost == b.IdnHost && a.Port == b.Port;
    internal static bool MarkerScreenshot(Uri uri) => uri.Scheme == "https" && uri.IsDefaultPort &&
        uri.UserInfo.Length == 0 && uri.IdnHost == "img.marker.io" && MarkerPath().IsMatch(uri.AbsolutePath);
    [GeneratedRegex(@"\A/s/[0-9a-fA-F]{24}/[0-9]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex MarkerPath();

    internal static bool StorageHost(string host) => host is "user-images.githubusercontent.com" or
        "private-user-images.githubusercontent.com" or "user-attachments.githubusercontent.com" or "objects.githubusercontent.com" or "cloud.githubusercontent.com" ||
        StorageBucket().IsMatch(host);
    [GeneratedRegex(@"^github-production-(?:user-asset|repository-file)-[a-z0-9-]+\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com$", RegexOptions.CultureInvariant)]
    private static partial Regex StorageBucket();

    internal static bool AllowedTransport(Uri u, AttachmentScope s) =>
        u.UserInfo.Length == 0 && (SameOrigin(u, s.Web) || (u.Scheme == "https" && u.IsDefaultPort && StorageHost(u.IdnHost)));

    internal static bool UserUpload(Uri u, AttachmentScope s)
    {
        if (!AllowedTransport(u, s)) return false;
        if (!SameOrigin(u, s.Web)) return u.IdnHost is "user-images.githubusercontent.com" or "private-user-images.githubusercontent.com" or "user-attachments.githubusercontent.com" ||
            u.IdnHost == "cloud.githubusercontent.com" && u.AbsolutePath.StartsWith("/assets/", StringComparison.Ordinal);
        var path = u.AbsolutePath;
        return UploadPath().IsMatch(path) ||
            (path.StartsWith("/" + s.Repository + "/", StringComparison.OrdinalIgnoreCase) &&
             LegacyPath().IsMatch(path[("/" + s.Repository).Length..]));
    }

    [GeneratedRegex(@"^/user-attachments/(?:files/[0-9]+/[^/]+|assets/[a-zA-Z0-9-]+)$")]
    private static partial Regex UploadPath();
    [GeneratedRegex(@"^/(?:files/[0-9]+/[^/]+|assets/[0-9]+/[a-zA-Z0-9-]+)$")]
    private static partial Regex LegacyPath();
    [GeneratedRegex("""(?:https?://[^\s<>"'\]]+)""", RegexOptions.IgnoreCase)]
    private static partial Regex MarkdownUrls();
    [GeneratedRegex("""<(/?)(a|img|source|video)\b([^>]{0,32768})>""", RegexOptions.IgnoreCase)]
    private static partial Regex HtmlTags();
    [GeneratedRegex("""\b(href|src|data-canonical-src|alt|title|name)\s*=\s*(?:"([^"]*)"|'([^']*)')""", RegexOptions.IgnoreCase)]
    private static partial Regex Attributes();

    internal static string FileName(string name)
    {
        var simple = Regex.Replace(name.Normalize(), @"[^\p{L}\p{M}\p{N} ._()-]", "_").Trim(' ', '.');
        if (Encoding.UTF8.GetByteCount(simple) > 220)
        {
            var extension = Path.GetExtension(simple);
            simple = string.Concat(simple.EnumerateRunes().Take(48).Select(r => r.ToString())).TrimEnd() + (Encoding.UTF8.GetByteCount(extension) <= 24 ? extension : "");
        }
        if (simple.Length == 0 || Regex.IsMatch(simple, @"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", RegexOptions.IgnoreCase))
            simple = "attachment" + (simple.Length == 0 ? "" : "-" + simple);
        return simple;
    }

    internal static void Discover(AttachmentScope scope, string source, string markdown, string html,
        Dictionary<string, GitHubAttachment> attachments, SortedSet<int>? pulls)
    {
        Uri? Resolve(string value) => Uri.TryCreate(scope.Web, WebUtility.HtmlDecode(value), out var uri) ? uri : null;
        GitHubAttachment? Add(Uri? uri, string? label = null)
        {
            if (uri is null) return null;
            var marker = MarkerScreenshot(uri);
            if (!marker && !UserUpload(uri, scope)) return null;
            var canonical = uri.GetLeftPart(UriPartial.Path);
            var id = GitHubAttachment.IdForUrl(uri);
            if (marker)
            {
                if (!attachments.TryGetValue(id, out var screenshot))
                    screenshot = new(id, "marker-screenshot-" + uri.Segments[2].TrimEnd('/'), canonical, source);
                if (!string.IsNullOrWhiteSpace(label)) screenshot = screenshot with { Name = FileName(label) };
                if (uri.AbsolutePath.EndsWith("/0", StringComparison.Ordinal)) screenshot = screenshot with { Url = canonical };
                screenshot.MarkerImages.Add(uri);
                return attachments[id] = screenshot;
            }
            var filename = Uri.UnescapeDataString(uri.AbsolutePath.Split('/')[^1]);
            if (!string.IsNullOrWhiteSpace(label) && Guid.TryParse(filename, out _)) filename = label;
            if (!attachments.TryGetValue(id, out var item))
                attachments[id] = item = new(id, FileName(filename), canonical, source);
            if (uri.Query.Length > 0 && !SameOrigin(uri, scope.Web)) item.RenderedDownload = uri;
            return item;
        }

        void Pull(Uri? uri)
        {
            if (pulls is null || uri is null || !SameOrigin(uri, scope.Web)) return;
            var pieces = uri.AbsolutePath.Trim('/').Split('/');
            if (pieces.Length >= 4 && string.Equals($"{pieces[0]}/{pieces[1]}", scope.Repository, StringComparison.OrdinalIgnoreCase) &&
                pieces[2] == "pull" && int.TryParse(pieces[3], out var number) && number > 0) pulls.Add(number);
        }

        GitHubAttachment? anchor = null;
        Uri? anchorUrl = null;
        foreach (Match tag in HtmlTags().Matches(html))
        {
            var name = tag.Groups[2].Value.ToLowerInvariant();
            if (tag.Groups[1].Length != 0)
            {
                if (name == "a") { anchor = null; anchorUrl = null; }
                continue;
            }
            var attrs = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (Match m in Attributes().Matches(tag.Groups[3].Value))
                attrs[m.Groups[1].Value] = m.Groups[2].Success ? m.Groups[2].Value : m.Groups[3].Value;
            var actual = Resolve(attrs.GetValueOrDefault(name == "a" ? "href" : "src", ""));
            var canonical = attrs.TryGetValue("data-canonical-src", out var raw) ? Resolve(raw) : null;
            var label = WebUtility.HtmlDecode(attrs.GetValueOrDefault("alt") ?? attrs.GetValueOrDefault("title"));
            if (name == "a") { Pull(actual); anchorUrl = actual; anchor = Add(actual); }
            else
            {
                var item = Add(canonical, label) ??
                    (actual is not null && MarkerScreenshot(actual) ? Add(actual, label) : anchor ?? Add(actual, label));
                var download = actual is not null && !SameOrigin(actual, scope.Web) ? actual : anchorUrl;
                if (item is { IsMarkerScreenshot: false } && download is not null && !SameOrigin(download, scope.Web) && AllowedTransport(download, scope))
                    item.RenderedDownload = download;
            }
        }
        foreach (Match raw in MarkdownUrls().Matches(markdown))
        {
            var value = raw.Value.TrimEnd('.', ',', ';');
            var excess = value.Count(c => c == ')') - value.Count(c => c == '(');
            while (excess-- > 0 && value.EndsWith(')')) value = value[..^1];
            var uri = Resolve(value);
            Pull(uri);
            Add(uri);
        }
    }
}
