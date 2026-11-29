using System.Text.Json;
using Microsoft.Extensions.Logging.Abstractions;
using Symphony.Core.Abstractions;
using Symphony.Core.Models;
using Symphony.Infrastructure.Agent.Codex;

// The trusted controller stages only the approved base blob in this ephemeral workspace.
if (args is not ["docs-install-heading-v1"]) return 2;
const string root = "/work";
const string file = "/work/README.md";
bool AllowedWorkspace() =>
    Directory.GetFileSystemEntries(root).SequenceEqual(new[] { file }) &&
    new FileInfo(file) is { LinkTarget: null, Length: <= 262144 } &&
    (File.GetAttributes(file) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) == 0;
if (!AllowedWorkspace()) return 3;
const string oldHeading = "## Instalation";
var source = await File.ReadAllTextAsync(file);
var lines = source.Split('\n');
if (lines.Count(line => line == oldHeading) != 1) return 3;
const string instruction = "Supply a single spelling correction for the README.md heading '## Instalation'. Return only a JSON object with two strings, old and replacement, containing the original and corrected Markdown heading. Do not call tools.";
var request = new AgentRunRequest("docs-heading", "docs-heading", "Installation heading",
    root, instruction, "codex app-server", 60000, 1, "never", "read-only", "read-only", 15000);
var runner = new CodexAgentRunner(new OfflineTracker(), NullLogger<CodexAgentRunner>.Instance);
var result = await runner.RunIssueAsync(request);
if (!result.Success)
{
    Console.Error.WriteLine($"Heading worker failed: {result.ErrorCode} (exit {result.ExitCode}).");
    if (Environment.GetEnvironmentVariable("SYMPHONY_SYNTHETIC_DIAGNOSTICS") == "1")
        Console.Error.WriteLine(result.Stderr);
    return 4;
}
if (!AllowedWorkspace() || await File.ReadAllTextAsync(file) != source) return 5;
string? proposal = null;
foreach (var line in result.Stdout.Split('\n', StringSplitOptions.RemoveEmptyEntries))
{
    using var notification = JsonDocument.Parse(line);
    var message = notification.RootElement;
    if (!message.TryGetProperty("method", out var method) || method.GetString() != "item/completed") continue;
    var item = message.GetProperty("params").GetProperty("item");
    if (item.GetProperty("type").GetString() is "reasoning" or "userMessage") continue;
    if (item.GetProperty("type").GetString() != "agentMessage" || proposal is not null) return 6;
    proposal = item.GetProperty("text").GetString();
}
if (proposal is null) return 6;
using var patch = JsonDocument.Parse(proposal);
var edit = patch.RootElement;
if (edit.ValueKind != JsonValueKind.Object || edit.EnumerateObject().Count() != 2 ||
    edit.GetProperty("old").GetString() != oldHeading ||
    edit.GetProperty("replacement").GetString() != "## Installation") return 7;
lines[Array.IndexOf(lines, oldHeading)] = edit.GetProperty("replacement").GetString()!;
Console.WriteLine(JsonSerializer.Serialize(new Dictionary<string, string> {
    ["README.md"] = string.Join("\n", lines)
}));
return 0;

sealed class OfflineTracker : ITrackerClient
{
    public Task<IReadOnlyList<NormalizedIssue>> FetchCandidateIssuesAsync(TrackerQuery query, CancellationToken cancellationToken = default) => throw new NotSupportedException();
    public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByStatesAsync(TrackerQuery query, IReadOnlyList<string> states, CancellationToken cancellationToken = default) => throw new NotSupportedException();
    public Task<IReadOnlyList<IssueStateSnapshot>> FetchIssueStatesByIdsAsync(TrackerQuery query, IReadOnlyList<string> issueIds, CancellationToken cancellationToken = default) => throw new NotSupportedException();
    public Task<GitHubGraphQlExecutionResult> ExecuteGitHubGraphQlAsync(TrackerQuery query, string graphQlDocument, string? variablesJson, CancellationToken cancellationToken = default) => throw new NotSupportedException();
}
