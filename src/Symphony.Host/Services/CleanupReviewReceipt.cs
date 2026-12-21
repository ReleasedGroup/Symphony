using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Symphony.Core.Abstractions;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

internal sealed record CleanupReviewTicket(string IssueId, string Identifier, long ClaimId, string InstanceId,
    string Owner, string Repository, WorkflowWorkspaceSettings Workspace);

internal sealed record CleanupReviewReceipt(long ClaimId, string Repository, string BaseBranch, string Fingerprint,
    string Outcome, string Reason, int? PullRequest, DateTimeOffset? RetryAfter)
{
    private const string EventName = "workspace_cleanup_review";

    internal static async Task<CleanupReviewReceipt?> ReadAsync(SymphonyDbContext db, CleanupReviewTicket ticket, CancellationToken token)
    {
        var json = await db.EventLog.AsNoTracking().Where(row => row.IssueId == ticket.IssueId && row.EventName == EventName)
            .OrderByDescending(row => row.Id).Select(row => row.DataJson).FirstOrDefaultAsync(token);
        var receipt = json is null ? null : JsonSerializer.Deserialize<CleanupReviewReceipt>(json);
        return receipt?.ClaimId == ticket.ClaimId && receipt.Repository == $"{ticket.Owner}/{ticket.Repository}" &&
               receipt.BaseBranch == ticket.Workspace.BaseBranch ? receipt : null;
    }

    internal void Record(SymphonyDbContext db, CleanupReviewTicket ticket, DateTimeOffset now)
    {
        db.EventLog.Add(new EventLogEntity
        {
            IssueId = ticket.IssueId, IssueIdentifier = ticket.Identifier, EventName = EventName,
            Message = $"Codex cleanup review for {ticket.Identifier}: {Outcome}. {Reason}",
            DataJson = JsonSerializer.Serialize(this), OccurredAtUtc = now
        });
    }
}

internal sealed record CleanupAnswer(string Outcome, string Reason, int? PullRequest)
{
    internal static CleanupAnswer Parse(string? text)
    {
        if (text is not null)
        {
            try
            {
                using var json = JsonDocument.Parse(text);
                var root = json.RootElement;
                if (root.ValueKind == JsonValueKind.Object &&
                    root.TryGetProperty("outcome", out var outcome) && outcome.ValueKind == JsonValueKind.String &&
                    root.TryGetProperty("reason", out var reason) && reason.ValueKind == JsonValueKind.String &&
                    root.TryGetProperty("pullRequest", out var pr) && reason.GetString()?.Trim() is { Length: > 0 } why)
                {
                    why = why[..Math.Min(why.Length, 1200)];
                    if (outcome.GetString() == "merged" && pr.ValueKind == JsonValueKind.Number && pr.TryGetInt32(out var n) && n > 0)
                        return new("merged", why, n);
                    if (outcome.GetString() is "discard" or "pending" && pr.ValueKind == JsonValueKind.Null)
                        return new(outcome.GetString()!, why, null);
                }
            }
            catch (JsonException) { }
        }
        return new("pending", "Codex did not return a complete cleanup decision.", null);
    }

    internal static async Task<bool> VerifyMergeAsync(ITrackerClient tracker, TrackerQuery query, CleanupReviewTicket ticket,
        int number, CancellationToken token)
    {
        const string document = """
            query CleanupMerge($owner:String!,$repo:String!,$number:Int!) {
              repository(owner:$owner,name:$repo) { pullRequest(number:$number) {
                merged baseRefName headRefName headRepository { nameWithOwner }
                closingIssuesReferences(first:100) { nodes { id } }
              } }
            }
            """;
        if (tracker is not Symphony.Infrastructure.Tracker.GitHub.IGitHubTrackerClient github) return false;
        var result = await github.ExecuteGitHubGraphQlAsync(query, document,
            JsonSerializer.Serialize(new { owner = ticket.Owner, repo = ticket.Repository, number }), token);
        if (!result.Success) return false;
        using var response = JsonDocument.Parse(result.PayloadJson);
        if (!response.RootElement.TryGetProperty("data", out var data) || data.ValueKind != JsonValueKind.Object ||
            !data.TryGetProperty("repository", out var repo) || repo.ValueKind != JsonValueKind.Object ||
            !repo.TryGetProperty("pullRequest", out var pr) || pr.ValueKind != JsonValueKind.Object ||
            !pr.GetProperty("merged").GetBoolean() || pr.GetProperty("baseRefName").GetString() != ticket.Workspace.BaseBranch)
            return false;
        var issueKey = WorkspacePathSafety.SanitizeIssueIdentifier(ticket.Identifier);
        var branch = pr.GetProperty("headRefName").GetString();
        var headRepo = pr.GetProperty("headRepository");
        return pr.GetProperty("closingIssuesReferences").GetProperty("nodes").EnumerateArray().Any(node => node.GetProperty("id").GetString() == ticket.IssueId) ||
               (headRepo.ValueKind == JsonValueKind.Object &&
                string.Equals(headRepo.GetProperty("nameWithOwner").GetString(), $"{ticket.Owner}/{ticket.Repository}", StringComparison.OrdinalIgnoreCase) &&
                (branch == $"symphony/{issueKey}" || branch?.StartsWith($"symphony/issue-{ticket.Identifier.TrimStart('#')}-", StringComparison.Ordinal) == true));
    }
}
