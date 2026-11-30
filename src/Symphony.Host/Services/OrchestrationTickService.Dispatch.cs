using Microsoft.EntityFrameworkCore;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

public sealed partial class OrchestrationTickService
{
    private async Task DispatchCandidatesAsync(
        WorkflowDefinition workflowDefinition,
        string apiKey,
        string instanceId,
        CancellationToken cancellationToken)
    {
        IReadOnlyList<NormalizedIssue> issues;
        var query = BuildTrackerQuery(workflowDefinition, apiKey);
        try
        {
            issues = await trackerClient.FetchCandidateIssuesAsync(query, cancellationToken);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception ex)
        {
            logger.LogWarning(
                ex,
                "Candidate fetch failed for {Owner}/{Repo}. Dispatch will be skipped this tick.",
                query.Owner,
                query.Repo);
            return;
        }

        await UpsertIssueCacheAsync(issues, cancellationToken);

        var runningIssues = await dbContext.Runs
            .Where(run => run.Status == RunStatusNames.Running)
            .ToListAsync(cancellationToken);

        var countsByState = runningIssues
            .GroupBy(run => NormalizeStateKey(run.State), StringComparer.OrdinalIgnoreCase)
            .ToDictionary(group => group.Key, group => group.Count(), StringComparer.OrdinalIgnoreCase);
        var runningIssueIds = new HashSet<string>(runningIssues.Select(run => run.IssueId), StringComparer.OrdinalIgnoreCase);

        var dueRetries = await dbContext.RetryQueue
            .FromSqlInterpolated($"""
                SELECT *
                FROM retry_queue
                WHERE DueAtUtc <= {timeProvider.GetUtcNow()}
                ORDER BY DueAtUtc
                """)
            .ToListAsync(cancellationToken);

        var candidatesById = issues.ToDictionary(issue => issue.Id, StringComparer.OrdinalIgnoreCase);
        foreach (var retryEntry in dueRetries)
        {
            if (!candidatesById.TryGetValue(retryEntry.IssueId, out var retryIssue))
            {
                await ReleaseRetryReservationAsync(
                    retryEntry.IssueId,
                    retryEntry.IssueIdentifier,
                    instanceId,
                    "retry candidate missing",
                    cancellationToken);
                continue;
            }

            if (!IsDispatchEligible(retryIssue, workflowDefinition, runningIssueIds, countsByState))
            {
                await ReleaseRetryReservationAsync(
                    retryEntry.IssueId,
                    retryEntry.IssueIdentifier,
                    instanceId,
                    "issue no longer eligible for dispatch",
                    cancellationToken);
                continue;
            }

            if (!HasGlobalSlot(workflowDefinition, runningIssueIds.Count) ||
                !HasStateSlot(retryIssue.State, workflowDefinition, countsByState))
            {
                await RescheduleRetryAsync(
                    retryEntry,
                    instanceId,
                    "no available orchestrator slots",
                    workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                    cancellationToken);
                continue;
            }

            if (await DispatchIssueAsync(retryIssue, workflowDefinition, instanceId, retryEntry.Attempt, countsByState, cancellationToken))
            {
                runningIssueIds.Add(retryIssue.Id);
            }
        }

        foreach (var issue in OrderIssuesForDispatch(issues))
        {
            if (!HasGlobalSlot(workflowDefinition, runningIssueIds.Count))
            {
                break;
            }

            if (!IsDispatchEligible(issue, workflowDefinition, runningIssueIds, countsByState))
            {
                continue;
            }

            if (await DispatchIssueAsync(issue, workflowDefinition, instanceId, attempt: null, countsByState, cancellationToken))
            {
                runningIssueIds.Add(issue.Id);
            }
        }
    }

    private async Task<bool> DispatchIssueAsync(
        NormalizedIssue issue,
        WorkflowDefinition workflowDefinition,
        string instanceId,
        int? attempt,
        Dictionary<string, int> countsByState,
        CancellationToken cancellationToken)
    {
        var claimed = await coordinationStore.TryClaimIssueAsync(
            issue.Id,
            issue.Identifier,
            ResolveLeaseName(),
            instanceId,
            cancellationToken);

        if (!claimed)
        {
            return false;
        }

        await using var dispatchGate = await managedControlService.TryEnterDispatchAsync(cancellationToken);
        if (dispatchGate is null)
        {
            await coordinationStore.ReleaseIssueClaimAsync(
                issue.Id, instanceId, "paused", cancellationToken);
            logger.LogInformation("Managed dispatch denied for {IssueIdentifier} by the dispatch gate.", issue.Identifier);
            return false;
        }

        var nowUtc = timeProvider.GetUtcNow();
        var run = await dbContext.Runs
            .Where(runEntity =>
                runEntity.IssueId == issue.Id &&
                (runEntity.Status == RunStatusNames.Running || runEntity.Status == RunStatusNames.Retrying))
            .SingleOrDefaultAsync(cancellationToken);

        if (run is null)
        {
            run = new RunEntity
            {
                Id = Guid.NewGuid().ToString("N"),
                IssueId = issue.Id,
                IssueIdentifier = issue.Identifier,
                OwnerInstanceId = instanceId,
                Status = RunStatusNames.Running,
                State = issue.State,
                CurrentRetryAttempt = attempt,
                StartedAtUtc = nowUtc
            };
            dbContext.Runs.Add(run);
        }
        else
        {
            // A worker can finish in another scope after this tick first tracked the run.
            // Reload under the dispatch transaction before reusing it for the next attempt.
            await dbContext.Entry(run).ReloadAsync(cancellationToken);
            run.OwnerInstanceId = instanceId;
            run.Status = RunStatusNames.Running;
            run.State = issue.State;
            run.CurrentRetryAttempt = attempt;
            run.CompletedAtUtc = null;
            run.RequestedStopReason = null;
            run.CleanupWorkspaceOnStop = false;
            run.SessionId = null;
            run.LastReportedInputTokens = 0;
            run.LastReportedOutputTokens = 0;
            run.LastReportedTotalTokens = 0;
        }

        var dispatchMessage = $"Issue {issue.Identifier} dispatched with attempt {(attempt.HasValue ? attempt.Value.ToString() : "initial")}.";
        run.LastEvent = "issue_dispatched";
        run.LastMessage = dispatchMessage;
        run.LastEventAtUtc = nowUtc;

        var runAttempt = new RunAttemptEntity
        {
            Id = Guid.NewGuid().ToString("N"),
            RunId = run.Id,
            IssueId = issue.Id,
            AttemptNumber = attempt,
            Status = RunStatusNames.Running,
            StartedAtUtc = nowUtc
        };
        dbContext.RunAttempts.Add(runAttempt);

        var retryEntry = await dbContext.RetryQueue.SingleOrDefaultAsync(
            retry => retry.IssueId == issue.Id,
            cancellationToken);
        if (retryEntry is not null)
        {
            dbContext.RetryQueue.Remove(retryEntry);
        }

        dbContext.EventLog.Add(new EventLogEntity
        {
            IssueId = issue.Id,
            IssueIdentifier = issue.Identifier,
            RunId = run.Id,
            RunAttemptId = runAttempt.Id,
            EventName = "issue_dispatched",
            Level = LogLevel.Information.ToString(),
            Message = dispatchMessage,
            OccurredAtUtc = nowUtc
        });

        await dbContext.SaveChangesAsync(cancellationToken);
        // Commit run and attempt metadata before the coordinator can launch. A later
        // cancellation must not roll back a run that has already started.
        await dispatchGate.CommitAsync(cancellationToken);

        // Recheck pause and the persisted lease under a fresh write gate. Keep
        // the gate through TryStartAsync so an external epoch update cannot
        // commit between the lease check and the coordinator start.
        await using var startGate = await managedControlService.TryEnterDispatchAsync(CancellationToken.None);
        var started = false;
        if (startGate is not null)
        {
            // Reserve worker liveness before the coordinator can launch and before
            // the short poll lease is released. This lease is renewed for the entire
            // attempt, including hooks and final persistence.
            var workerLeaseTtl = TimeSpan.FromSeconds(Math.Max(orchestrationOptions.LeaseTtlSeconds,
                workflowDefinition.Runtime.Hooks.TimeoutMs / 1000d * 3 + 60));
            var workerLease = new InstanceLeaseEntity
            {
                LeaseName = WorkerLeaseNames.ForAttempt(run.Id, runAttempt.Id),
                OwnerInstanceId = instanceId,
                AcquiredAtUtc = timeProvider.GetUtcNow(),
                UpdatedAtUtc = timeProvider.GetUtcNow(),
                ExpiresAtUtc = timeProvider.GetUtcNow().Add(workerLeaseTtl)
            };
            dbContext.InstanceLeases.Add(workerLease);
            await dbContext.SaveChangesAsync(CancellationToken.None);
            var dispatchCommitted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            try
            {
                started = await issueExecutionCoordinator.TryStartAsync(
                    new IssueExecutionRequest(
                        run.Id,
                        runAttempt.Id,
                        instanceId,
                        attempt,
                        issue,
                        workflowDefinition,
                        workerLeaseTtl,
                        dispatchCommitted.Task),
                    CancellationToken.None);
                if (!started)
                {
                    dbContext.InstanceLeases.Remove(workerLease);
                    await dbContext.SaveChangesAsync(CancellationToken.None);
                }
                await startGate.CommitAsync(CancellationToken.None);
                dispatchCommitted.SetResult();
            }
            finally
            {
                // A failed commit must never launch work against an uncommitted lease.
                dispatchCommitted.TrySetCanceled();
            }
        }

        if (!started)
        {
            run.Status = RunStatusNames.Retrying;
            run.CurrentRetryAttempt = attempt.HasValue ? attempt.Value + 1 : 1;
            run.LastEvent = "dispatch_failed";
            run.LastMessage = startGate is null
                ? "Managed pause prevented execution after dispatch was reserved."
                : "Issue execution coordinator rejected the dispatch request.";
            run.LastEventAtUtc = nowUtc;
            runAttempt.Status = RunStatusNames.Failed;
            runAttempt.Error = run.LastMessage;
            runAttempt.CompletedAtUtc = nowUtc;

            dbContext.RetryQueue.Add(new RetryQueueEntity
            {
                IssueId = issue.Id,
                IssueIdentifier = issue.Identifier,
                RunId = run.Id,
                OwnerInstanceId = instanceId,
                Attempt = run.CurrentRetryAttempt.Value,
                DueAtUtc = nowUtc.AddSeconds(10),
                DelayType = RetryDelayTypes.Backoff,
                Error = startGate is null ? "managed pause before execution" : "failed to start issue execution coordinator",
                MaxBackoffMs = workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                CreatedAtUtc = nowUtc,
                UpdatedAtUtc = nowUtc
            });

            await dbContext.SaveChangesAsync(CancellationToken.None);
            return false;
        }

        var stateKey = NormalizeStateKey(issue.State);
        countsByState[stateKey] = countsByState.GetValueOrDefault(stateKey) + 1;
        return true;
    }

    private bool IsDispatchEligible(
        NormalizedIssue issue,
        WorkflowDefinition workflowDefinition,
        HashSet<string> runningIssueIds,
        IReadOnlyDictionary<string, int> countsByState)
    {
        if (string.IsNullOrWhiteSpace(issue.Id) ||
            string.IsNullOrWhiteSpace(issue.Identifier) ||
            string.IsNullOrWhiteSpace(issue.Title) ||
            string.IsNullOrWhiteSpace(issue.State))
        {
            return false;
        }

        if (runningIssueIds.Contains(issue.Id))
        {
            return false;
        }

        if (MatchesTerminalState(issue.State, workflowDefinition.Runtime.Tracker.TerminalStates))
        {
            return false;
        }

        if (!IssueStateMatcher.MatchesConfiguredActiveState(issue.State, workflowDefinition.Runtime.Tracker.ActiveStates))
        {
            return false;
        }

        if (!HasStateSlot(issue.State, workflowDefinition, countsByState))
        {
            return false;
        }

        return PassesBlockerRule(issue, workflowDefinition);
    }

    private static bool PassesBlockerRule(NormalizedIssue issue, WorkflowDefinition workflowDefinition)
    {
        if (!NormalizeStateKey(issue.State).Equals("todo", StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }

        return issue.BlockedBy.All(blocker =>
            string.IsNullOrWhiteSpace(blocker.State) ||
            MatchesTerminalState(blocker.State, workflowDefinition.Runtime.Tracker.TerminalStates));
    }

    private static bool HasGlobalSlot(WorkflowDefinition workflowDefinition, int runningCount)
    {
        return runningCount < workflowDefinition.Runtime.Agent.MaxConcurrentAgents;
    }

    private static bool HasStateSlot(
        string state,
        WorkflowDefinition workflowDefinition,
        IReadOnlyDictionary<string, int> countsByState)
    {
        var stateKey = NormalizeStateKey(state);
        var currentCount = countsByState.GetValueOrDefault(stateKey);
        if (!workflowDefinition.Runtime.Agent.MaxConcurrentAgentsByState.TryGetValue(stateKey, out var limit))
        {
            limit = workflowDefinition.Runtime.Agent.MaxConcurrentAgents;
        }

        return currentCount < limit;
    }

    private async Task ReleaseRetryReservationAsync(
        string issueId,
        string issueIdentifier,
        string instanceId,
        string reason,
        CancellationToken cancellationToken)
    {
        var run = await dbContext.Runs
            .Where(runEntity => runEntity.IssueId == issueId && runEntity.Status == RunStatusNames.Retrying)
            .ToListAsync(cancellationToken);

        var latestRun = run
            .OrderByDescending(runEntity => runEntity.StartedAtUtc)
            .FirstOrDefault();

        if (latestRun is not null)
        {
            latestRun.Status = RunStatusNames.ReleasedIneligible;
            latestRun.CompletedAtUtc = timeProvider.GetUtcNow();
            latestRun.LastEvent = "claim_released";
            latestRun.LastMessage = reason;
            latestRun.LastEventAtUtc = timeProvider.GetUtcNow();
        }

        var retryEntry = await dbContext.RetryQueue.SingleOrDefaultAsync(
            retry => retry.IssueId == issueId,
            cancellationToken);
        if (retryEntry is not null)
        {
            dbContext.RetryQueue.Remove(retryEntry);
        }

        await coordinationStore.ReleaseIssueClaimAsync(issueId, instanceId, RunStatusNames.ReleasedIneligible, cancellationToken);
        await dbContext.SaveChangesAsync(cancellationToken);
    }

    private async Task RescheduleRetryAsync(
        RetryQueueEntity retryEntry,
        string instanceId,
        string error,
        int maxRetryBackoffMs,
        CancellationToken cancellationToken)
    {
        var nextAttempt = retryEntry.Attempt + 1;
        retryEntry.OwnerInstanceId = instanceId;
        retryEntry.Attempt = nextAttempt;
        retryEntry.Error = error;
        retryEntry.DelayType = RetryDelayTypes.Backoff;
        retryEntry.MaxBackoffMs = maxRetryBackoffMs;
        retryEntry.DueAtUtc = timeProvider.GetUtcNow().AddMilliseconds(ComputeBackoffMs(nextAttempt, maxRetryBackoffMs));
        retryEntry.UpdatedAtUtc = timeProvider.GetUtcNow();
        await dbContext.SaveChangesAsync(cancellationToken);
    }

    private static int ComputeBackoffMs(int attempt, int maxRetryBackoffMs)
    {
        var exponent = Math.Max(attempt - 1, 0);
        var delayMs = 10_000 * (int)Math.Pow(2, exponent);
        return Math.Min(delayMs, maxRetryBackoffMs);
    }

    private static string NormalizeStateKey(string state) => state.Trim().ToLowerInvariant();

    internal static bool MatchesTerminalState(string state, IReadOnlyList<string> terminalStates)
    {
        if (terminalStates.Count == 0)
        {
            return IssueStateMatcher.IsClosedState(state);
        }

        return terminalStates.Any(terminalState =>
            terminalState.Trim().Equals(state.Trim(), StringComparison.OrdinalIgnoreCase) ||
            (IssueStateMatcher.IsClosedState(terminalState) && IssueStateMatcher.IsClosedState(state)));
    }

    private static IEnumerable<NormalizedIssue> OrderIssuesForDispatch(IEnumerable<NormalizedIssue> issues)
    {
        return issues
            .OrderBy(issue => issue.Priority.HasValue ? 0 : 1)
            .ThenBy(issue => issue.Priority ?? int.MaxValue)
            .ThenBy(issue => issue.CreatedAt ?? DateTimeOffset.MaxValue)
            .ThenBy(issue => issue.Identifier, StringComparer.OrdinalIgnoreCase)
            .ThenBy(issue => issue.Id, StringComparer.OrdinalIgnoreCase);
    }
}
