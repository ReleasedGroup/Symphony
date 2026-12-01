using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Host.Services;

public sealed class RuntimeStateService(
    SymphonyDbContext dbContext,
    TimeProvider timeProvider)
{
    public async Task<object> GetStateAsync(CancellationToken cancellationToken)
    {
        if (dbContext.Database.CurrentTransaction is not null)
            return await ReadStateAsync(cancellationToken);

        // A cleanup transfers tokens, runtime and the latest quota in one transaction.
        // Read one consistent snapshot across those tables without acquiring a writer lock.
        await dbContext.Database.OpenConnectionAsync(cancellationToken);
        try
        {
            var connection = (SqliteConnection)dbContext.Database.GetDbConnection();
            await using var read = connection.BeginTransaction(deferred: true);
            await using var enlisted = await dbContext.Database.UseTransactionAsync(read, cancellationToken);
            var state = await ReadStateAsync(cancellationToken);
            await read.CommitAsync(cancellationToken);
            return state;
        }
        finally { await dbContext.Database.CloseConnectionAsync(); }
    }

    private async Task<object> ReadStateAsync(CancellationToken cancellationToken)
    {
        var generatedAt = timeProvider.GetUtcNow();
        var totals = await dbContext.RuntimeTotals.AsNoTracking().Select(retired => new
        {
            InputTokens = retired.InputTokens + dbContext.Runs.Sum(run => (long)run.InputTokens),
            OutputTokens = retired.OutputTokens + dbContext.Runs.Sum(run => (long)run.OutputTokens),
            TotalTokens = retired.TotalTokens + dbContext.Runs.Sum(run => (long)run.TotalTokens),
            retired.SecondsRunning,
            retired.RateLimitsEventId,
            retired.RateLimitsJson
        }).SingleAsync(cancellationToken);
        var runningRuns = (await dbContext.Runs
            .AsNoTracking()
            .Where(run => run.Status == RunStatusNames.Running)
            .ToListAsync(cancellationToken))
            .OrderBy(run => run.StartedAtUtc)
            .ToList();
        var retryEntries = (await dbContext.RetryQueue
            .AsNoTracking()
            .ToListAsync(cancellationToken))
            .OrderBy(entry => entry.DueAtUtc)
            .ToList();
        var attempts = await dbContext.RunAttempts
            .AsNoTracking()
            .ToListAsync(cancellationToken);
        var latestRateLimits = await dbContext.EventLog
            .AsNoTracking()
            .Where(entry => entry.EventName == "rate_limits_updated" && entry.DataJson != null)
            .OrderByDescending(entry => entry.Id)
            .Select(entry => new { entry.Id, entry.DataJson, entry.OccurredAtUtc })
            .FirstOrDefaultAsync(cancellationToken);
        var currentLimits = latestRateLimits?.Id > totals.RateLimitsEventId ? latestRateLimits : null;
        var issueCacheEntries = (await dbContext.IssueCache
            .AsNoTracking()
            .ToListAsync(cancellationToken))
            .OrderByDescending(entry => entry.UpdatedAtUtc ?? entry.CachedAtUtc)
            .ToList();
        var recentActivity = await GetRecentVisibleEventLogEntriesAsync(
            DashboardEventPresentation.Significant(dbContext),
            limit: 24,
            cancellationToken);
        var leases = (await dbContext.InstanceLeases
            .AsNoTracking()
            .ToListAsync(cancellationToken))
            .OrderBy(entry => entry.LeaseName, StringComparer.OrdinalIgnoreCase)
            .ThenByDescending(entry => entry.UpdatedAtUtc)
            .ToList();
        var issueCacheById = issueCacheEntries.ToDictionary(entry => entry.IssueId);
        var runningIssueIds = runningRuns.Select(run => run.IssueId).ToHashSet(StringComparer.Ordinal);
        var retryIssueIds = retryEntries.Select(entry => entry.IssueId).ToHashSet(StringComparer.Ordinal);

        var secondsRunning = totals.SecondsRunning + attempts.Sum(attempt =>
            RunAttemptRuntime.CalculateSeconds(attempt.StartedAtUtc, attempt.CompletedAtUtc, attempt.Status, generatedAt));

        return new
        {
            generated_at = generatedAt,
            counts = new
            {
                running = runningRuns.Count,
                retrying = retryEntries.Count,
                tracked = issueCacheEntries.Count
            },
            running = runningRuns.Select(run =>
            {
                issueCacheById.TryGetValue(run.IssueId, out var cachedIssue);
                return new
                {
                    run_id = run.Id,
                    issue_id = run.IssueId,
                    issue_identifier = run.IssueIdentifier,
                    title = cachedIssue?.Title,
                    url = cachedIssue?.Url,
                    milestone = cachedIssue?.Milestone,
                    labels = ParseJsonValue(cachedIssue?.LabelsJson),
                    state = run.State,
                    session_id = run.SessionId,
                    turn_count = run.TurnCount,
                    last_event = run.LastEvent,
                    last_message = DashboardEventPresentation.GetVisibleMessage(run.LastEvent, run.LastMessage),
                    started_at = run.StartedAtUtc,
                    last_event_at = run.LastEventAtUtc,
                    tokens = new
                    {
                        input_tokens = run.InputTokens,
                        output_tokens = run.OutputTokens,
                        total_tokens = run.TotalTokens
                    }
                };
            }),
            retrying = retryEntries.Select(entry =>
            {
                issueCacheById.TryGetValue(entry.IssueId, out var cachedIssue);
                return new
                {
                    issue_id = entry.IssueId,
                    issue_identifier = entry.IssueIdentifier,
                    title = cachedIssue?.Title,
                    url = cachedIssue?.Url,
                    milestone = cachedIssue?.Milestone,
                    labels = ParseJsonValue(cachedIssue?.LabelsJson),
                    attempt = entry.Attempt,
                    due_at = entry.DueAtUtc,
                    error = entry.Error
                };
            }),
            tracked = new
            {
                total = issueCacheEntries.Count,
                by_state = issueCacheEntries
                    .GroupBy(entry => string.IsNullOrWhiteSpace(entry.State) ? "Unknown" : entry.State)
                    .OrderByDescending(group => group.Count())
                    .ThenBy(group => group.Key, StringComparer.OrdinalIgnoreCase)
                    .Select(group => new
                    {
                        state = group.Key,
                        count = group.Count()
                    }),
                recently_updated = issueCacheEntries
                    .Take(18)
                    .Select(entry => new
                    {
                        issue_id = entry.IssueId,
                        issue_identifier = entry.Identifier,
                        title = entry.Title,
                        state = entry.State,
                        status = retryIssueIds.Contains(entry.IssueId)
                            ? RunStatusNames.Retrying
                            : runningIssueIds.Contains(entry.IssueId)
                                ? RunStatusNames.Running
                                : "tracked",
                        milestone = entry.Milestone,
                        updated_at = entry.UpdatedAtUtc ?? entry.CachedAtUtc,
                        url = entry.Url,
                        labels = ParseJsonValue(entry.LabelsJson)
                    })
            },
            activity = recentActivity.Select(entry => new
            {
                at = entry.OccurredAtUtc,
                issue_id = entry.IssueId,
                issue_identifier = entry.IssueIdentifier,
                session_id = entry.SessionId,
                level = entry.Level,
                @event = entry.EventName,
                message = DashboardEventPresentation.GetVisibleMessage(entry.EventName, entry.Message)
            }),
            coordination = new
            {
                leases = leases.Select(entry => new
                {
                    lease_name = entry.LeaseName,
                    owner_instance_id = entry.OwnerInstanceId,
                    acquired_at = entry.AcquiredAtUtc,
                    updated_at = entry.UpdatedAtUtc,
                    expires_at = entry.ExpiresAtUtc,
                    is_expired = entry.ExpiresAtUtc <= generatedAt
                })
            },
            codex_totals = new
            {
                input_tokens = totals.InputTokens,
                output_tokens = totals.OutputTokens,
                total_tokens = totals.TotalTokens,
                seconds_running = Math.Round(secondsRunning, 3)
            },
            rate_limits = ParseJsonValue(currentLimits?.DataJson ?? totals.RateLimitsJson),
            rate_limits_reported_at = currentLimits?.OccurredAtUtc
        };
    }

    public async Task<(bool Found, object? Payload)> GetIssueStateAsync(
        string issueIdentifier,
        CancellationToken cancellationToken)
    {
        var latestRun = (await dbContext.Runs
            .AsNoTracking()
            .Where(run => run.IssueIdentifier == issueIdentifier)
            .ToListAsync(cancellationToken))
            .OrderByDescending(run => run.StartedAtUtc)
            .FirstOrDefault();
        var workspaceRecord = await dbContext.WorkspaceRecords
            .AsNoTracking()
            .SingleOrDefaultAsync(record => record.IssueIdentifier == issueIdentifier, cancellationToken);
        var retryEntry = await dbContext.RetryQueue
            .AsNoTracking()
            .SingleOrDefaultAsync(entry => entry.IssueIdentifier == issueIdentifier, cancellationToken);
        var issueCache = await dbContext.IssueCache
            .AsNoTracking()
            .SingleOrDefaultAsync(entry => entry.Identifier == issueIdentifier, cancellationToken);
        var recentEvents = await GetRecentVisibleEventLogEntriesAsync(
            DashboardEventPresentation.Significant(dbContext)
                .Where(entry => entry.IssueIdentifier == issueIdentifier),
            limit: 20,
            cancellationToken);

        if (latestRun is null && workspaceRecord is null && retryEntry is null && issueCache is null && recentEvents.Count == 0 &&
            !await dbContext.EventLog.AnyAsync(entry => entry.IssueIdentifier == issueIdentifier, cancellationToken))
        {
            return (false, null);
        }

        var issueId = latestRun?.IssueId ?? workspaceRecord?.IssueId ?? retryEntry?.IssueId ?? issueCache?.IssueId;
        var attemptCount = issueId is null
            ? 0
            : await dbContext.RunAttempts.CountAsync(attempt => attempt.IssueId == issueId, cancellationToken);
        var lastError = issueId is null
            ? null
            : (await dbContext.RunAttempts
                .AsNoTracking()
                .Where(attempt => attempt.IssueId == issueId && attempt.Error != null)
                .ToListAsync(cancellationToken))
                .OrderByDescending(attempt => attempt.CompletedAtUtc ?? attempt.StartedAtUtc)
                .Select(attempt => attempt.Error)
                .FirstOrDefault();

        var payload = new
        {
            issue_identifier = issueIdentifier,
            issue_id = issueId,
            status = latestRun?.Status ?? (retryEntry is null ? "tracked" : RunStatusNames.Retrying),
            workspace = new
            {
                path = workspaceRecord?.WorkspacePath
            },
            attempts = new
            {
                restart_count = Math.Max(attemptCount - 1, 0),
                current_retry_attempt = latestRun?.CurrentRetryAttempt ?? retryEntry?.Attempt
            },
            running = latestRun is null
                ? null
                : new
                {
                    session_id = latestRun.SessionId,
                    turn_count = latestRun.TurnCount,
                    state = latestRun.State,
                    started_at = latestRun.StartedAtUtc,
                    last_event = latestRun.LastEvent,
                    last_message = DashboardEventPresentation.GetVisibleMessage(latestRun.LastEvent, latestRun.LastMessage),
                    last_event_at = latestRun.LastEventAtUtc,
                    tokens = new
                    {
                        input_tokens = latestRun.InputTokens,
                        output_tokens = latestRun.OutputTokens,
                        total_tokens = latestRun.TotalTokens
                    }
                },
            retry = retryEntry is null
                ? null
                : new
                {
                    attempt = retryEntry.Attempt,
                    due_at = retryEntry.DueAtUtc,
                    error = retryEntry.Error
                },
            logs = new
            {
                codex_session_logs = Array.Empty<object>()
            },
            recent_events = recentEvents
                .OrderBy(entry => entry.OccurredAtUtc)
                .Select(entry => new
                {
                    at = entry.OccurredAtUtc,
                    @event = entry.EventName,
                    message = DashboardEventPresentation.GetVisibleMessage(entry.EventName, entry.Message)
                }),
            last_error = lastError,
            tracked = new
            {
                title = issueCache?.Title,
                url = issueCache?.Url,
                priority = issueCache?.Priority,
                cache_state = issueCache?.State,
                milestone = issueCache?.Milestone,
                updated_at = issueCache?.UpdatedAtUtc ?? issueCache?.CachedAtUtc,
                labels = ParseJsonValue(issueCache?.LabelsJson),
                blocked_by = ParseJsonValue(issueCache?.BlockedByJson),
                pull_requests = ParseJsonValue(issueCache?.PullRequestsJson)
            }
        };

        return (true, payload);
    }

    private static object? ParseJsonValue(string? json)
    {
        if (string.IsNullOrWhiteSpace(json))
        {
            return null;
        }

        using var document = JsonDocument.Parse(json);
        return document.RootElement.Clone();
    }

    private static async Task<List<EventLogEntity>> GetRecentVisibleEventLogEntriesAsync(
        IQueryable<EventLogEntity> query,
        int limit,
        CancellationToken cancellationToken)
    {
        // SQLite cannot order DateTimeOffset directly. Sort the newest matching batch by
        // timestamp and project only the display fields so protocol payloads stay in SQLite.
        var recent = await query
            .OrderByDescending(entry => entry.Id)
            .Take(Math.Max(limit * 2, 32))
            .Select(entry => new EventLogEntity
            {
                Id = entry.Id, IssueId = entry.IssueId, IssueIdentifier = entry.IssueIdentifier, SessionId = entry.SessionId,
                OccurredAtUtc = entry.OccurredAtUtc, Level = entry.Level, EventName = entry.EventName, Message = entry.Message
            })
            .ToListAsync(cancellationToken);
        return recent.OrderByDescending(entry => entry.OccurredAtUtc).ThenByDescending(entry => entry.Id).Take(limit).ToList();
    }
}
