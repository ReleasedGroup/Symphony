using System.Text.RegularExpressions;

namespace Symphony.Core.Models;

public static partial class SecretRedactor
{
    public static string? Redact(string? value, params string?[] knownSecrets)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return value;
        }

        var redacted = MarkerScreenshotQuery().Replace(RedactTokens(value, knownSecrets)!, "${path}");
        return AuthorizationHeaderRegex().Replace(redacted, "${prefix}***");
    }

    // Structured file editors already mask sensitive keys; scrub token-shaped content
    // without rewriting their surrounding TOML/JSON syntax.
    public static string? RedactTokens(string? value, params string?[] knownSecrets)
    {
        if (string.IsNullOrEmpty(value)) return value;
        var redacted = BearerTokenRegex().Replace(value, "Bearer ***");
        redacted = GitHubTokenRegex().Replace(redacted, "***");
        redacted = OpenAiTokenRegex().Replace(redacted, "***");

        foreach (var secret in knownSecrets)
        {
            if (string.IsNullOrWhiteSpace(secret) || secret.Length < 4)
            {
                continue;
            }

            redacted = redacted.Replace(secret, "***", StringComparison.Ordinal);
        }

        return redacted;
    }

    [GeneratedRegex(@"Bearer\s+[A-Za-z0-9_\-\.=]+", RegexOptions.IgnoreCase)]
    private static partial Regex BearerTokenRegex();

    [GeneratedRegex(@"github_pat_[A-Za-z0-9_]+|gh[opusr]_[A-Za-z0-9]+", RegexOptions.IgnoreCase)]
    private static partial Regex GitHubTokenRegex();

    [GeneratedRegex(@"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{16,}")]
    private static partial Regex OpenAiTokenRegex();

    [GeneratedRegex("""(?<path>https://img\.marker\.io/s/[0-9a-f]{24}/[0-9]+)\?(?:[^\s<>"'()\[\]\\]|\\u[0-9a-f]{4})+""", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)]
    private static partial Regex MarkerScreenshotQuery();

    [GeneratedRegex(@"(?<prefix>(?:authorization|x-auth-token)\s*[:=]\s*)(?:(?:Bearer|Basic)\s+)?\S+", RegexOptions.IgnoreCase)]
    private static partial Regex AuthorizationHeaderRegex();
}
