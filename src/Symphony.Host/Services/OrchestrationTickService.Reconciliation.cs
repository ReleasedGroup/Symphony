using Microsoft.EntityFrameworkCore;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

public sealed partial class OrchestrationTickService
{
    private async Task RecoverOrphanedStateAsync(
        string instanceId,
        WorkflowDefinition workflowDefinition,
        CancellationToken cancellationToken)
    {
        // Serialize the liveness check and takeover with heartbeat renewal.
        await using var recovery = await dbContext.Database.BeginTransactionAsync(cancellationToken);
        var nowUtc = timeProvider.GetUtcNow();
        var leaseName = ResolveLeaseName();
        var liveLeaseOwners = (await dbContext.InstanceLeases
            .Where(lease => lease.LeaseName == leaseName)
            .ToListAsync(cancellationToken))
            .Where(lease => lease.ExpiresAtUtc > nowUtc)
            .Select(lease => lease.OwnerInstanceId)
            .ToList();
        var liveOwnerSet = new HashSet<string>(liveLeaseOwners, StringComparer.OrdinalIgnoreCase);

        var orphanedRuns = await dbContext.Runs
            .Where(run =>
                (run.Status == RunStatusNames.Running || run.Status == RunStatusNames.Retrying) &&
                run.OwnerInstanceId != instanceId)
            .ToListAsync(cancellationToken);

        foreach (var run in orphanedRuns)
        {
            if (liveOwnerSet.Contains(run.OwnerInstanceId) ||
                await dbContext.HasLiveWorkerForRunAsync(run.Id, nowUtc, cancellationToken))
            {
                continue;
            }

            var claim = await dbContext.DispatchClaims.SingleOrDefaultAsync(
                entity => entity.IssueId == run.IssueId && entity.Status == "active",
                cancellationToken);

            if (claim is not null &&
                !claim.ClaimedByInstanceId.Equals(instanceId, StringComparison.OrdinalIgnoreCase) &&
                liveOwnerSet.Contains(claim.ClaimedByInstanceId))
            {
                continue;
            }

            if (claim is not null)
            {
                claim.ClaimedByInstanceId = instanceId;
                claim.UpdatedAtUtc = nowUtc;
            }

            if (run.Status == RunStatusNames.Retrying)
            {
                run.OwnerInstanceId = instanceId;
                var retry = await dbContext.RetryQueue.SingleOrDefaultAsync(
                    retryEntity => retryEntity.IssueId == run.IssueId,
                    cancellationToken);
                if (retry is not null)
                {
                    retry.OwnerInstanceId = instanceId;
                    retry.UpdatedAtUtc = nowUtc;
                }

                continue;
            }

            var activeAttempt = await dbContext.RunAttempts
                .Where(attempt => attempt.RunId == run.Id && attempt.CompletedAtUtc == null)
                .ToListAsync(cancellationToken);

            var latestAttempt = activeAttempt
                .OrderByDescending(attempt => attempt.StartedAtUtc)
                .FirstOrDefault();

            if (latestAttempt is not null)
            {
                latestAttempt.Status = RunStatusNames.Failed;
                latestAttempt.Error = "recovered after instance takeover";
                latestAttempt.CompletedAtUtc = nowUtc;
            }

            run.OwnerInstanceId = instanceId;
            run.Status = RunStatusNames.Retrying;
            run.CurrentRetryAttempt = (run.CurrentRetryAttempt ?? 0) + 1;
            run.LastEvent = "orphaned_run_recovered";
            run.LastMessage = "Recovered after instance takeover.";
            run.LastEventAtUtc = nowUtc;

            await UpsertRetryEntryAsync(
                run,
                instanceId,
                run.CurrentRetryAttempt.Value,
                RetryDelayTypes.Backoff,
                "recovered after instance takeover",
                nowUtc.AddSeconds(1),
                workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                cancellationToken);
        }

        await dbContext.SaveChangesAsync(cancellationToken);
        await recovery.CommitAsync(cancellationToken);
    }

    private async Task ReconcileRunningIssuesAsync(
        WorkflowDefinition workflowDefinition,
        string? apiKey,
        WorkflowLoadException? preflightError,
        string instanceId,
        CancellationToken cancellationToken)
    {
        var runningIssues = await dbContext.Runs
            .Where(run => run.Status == RunStatusNames.Running)
            .ToListAsync(cancellationToken);

        if (runningIssues.Count == 0)
        {
            return;
        }

        await ReconcileStalledRunsAsync(runningIssues, workflowDefinition, instanceId, cancellationToken);
        runningIssues.RemoveAll(run => run.Status != RunStatusNames.Running || run.RequestedStopReason is not null);

        if (preflightError is not null || apiKey is null)
        {
            return;
        }

        var refreshedStates = await TryFetchIssuesByIdsAsync(
            workflowDefinition,
            apiKey,
            runningIssues.Select(run => run.IssueId).ToList(),
            "Running issue reconciliation failed; active runs will continue.",
            cancellationToken);
        if (refreshedStates is null)
        {
            return;
        }

        var refreshedById = refreshedStates.ToDictionary(state => state.Id, StringComparer.Ordinal);
        foreach (var run in runningIssues)
        {
            if (!refreshedById.TryGetValue(run.IssueId, out var refreshedState))
            {
                // A successful omission means loss of visibility, never permission to delete.
                await RequestRunStopAsync(run, RunStopReasons.Inactive, cleanupWorkspace: false,
                    workflowDefinition.Runtime.Agent.MaxRetryBackoffMs, instanceId, cancellationToken);
                continue;
            }

            run.State = refreshedState.State;

            if (MatchesTerminalState(refreshedState.State, workflowDefinition.Runtime.Tracker.TerminalStates))
            {
                await RequestRunStopAsync(
                    run,
                    RunStopReasons.Terminal,
                    cleanupWorkspace: true,
                    workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                    instanceId,
                    cancellationToken);
                continue;
            }

            if (!workflowDefinition.Runtime.Tracker.Allows(refreshedState))
            {
                await RequestRunStopAsync(
                    run,
                    RunStopReasons.Inactive,
                    cleanupWorkspace: true,
                    workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                    instanceId,
                    cancellationToken);
            }
        }

        await dbContext.SaveChangesAsync(cancellationToken);
    }

    private async Task ReconcileStalledRunsAsync(
        IReadOnlyList<RunEntity> runningIssues,
        WorkflowDefinition workflowDefinition,
        string instanceId,
        CancellationToken cancellationToken)
    {
        var stallTimeoutMs = workflowDefinition.Runtime.Codex.StallTimeoutMs;
        if (stallTimeoutMs <= 0)
        {
            return;
        }

        var nowUtc = timeProvider.GetUtcNow();
        foreach (var run in runningIssues.Where(run => run.OwnerInstanceId.Equals(instanceId, StringComparison.OrdinalIgnoreCase)))
        {
            var lastActivity = run.LastEventAtUtc ?? run.StartedAtUtc;
            if ((nowUtc - lastActivity).TotalMilliseconds <= stallTimeoutMs || issueExecutionCoordinator.HasPendingWorkspaceCheck(run.Id, nowUtc))
            {
                continue;
            }

            await RequestRunStopAsync(
                run,
                RunStopReasons.Stalled,
                cleanupWorkspace: false,
                workflowDefinition.Runtime.Agent.MaxRetryBackoffMs,
                instanceId,
                cancellationToken);
        }
    }

    private async Task RequestRunStopAsync(
        RunEntity run,
        string stopReason,
        bool cleanupWorkspace,
        int maxRetryBackoffMs,
        string instanceId,
        CancellationToken cancellationToken)
    {
        run.RequestedStopReason = stopReason;
        run.CleanupWorkspaceOnStop = cleanupWorkspace;
        run.LastEvent = "stop_requested";
        run.LastMessage = stopReason;
        run.LastEventAtUtc = timeProvider.GetUtcNow();

        await dbContext.SaveChangesAsync(cancellationToken);

        if (!run.OwnerInstanceId.Equals(instanceId, StringComparison.OrdinalIgnoreCase) &&
            await dbContext.HasLiveWorkerForRunAsync(run.Id, timeProvider.GetUtcNow(), cancellationToken))
        {
            // The foreign worker observes this persisted stop request via its heartbeat.
            return;
        }

        if (!run.OwnerInstanceId.Equals(instanceId, StringComparison.OrdinalIgnoreCase))
        {
            var ownerLeases = await dbContext.InstanceLeases
                .Where(lease => lease.OwnerInstanceId == run.OwnerInstanceId)
                .ToListAsync(cancellationToken);
            if (ownerLeases.Any(lease => lease.ExpiresAtUtc > timeProvider.GetUtcNow()))
            {
                return;
            }
        }

        var stopRequested = await issueExecutionCoordinator.TryStopAsync(run.IssueId, cancellationToken);
        if (stopRequested)
        {
            return;
        }

        var nowUtc = timeProvider.GetUtcNow();
        var activeAttempt = await dbContext.RunAttempts
            .Where(attempt => attempt.RunId == run.Id && attempt.CompletedAtUtc == null)
            .ToListAsync(cancellationToken);

        var latestAttempt = activeAttempt
            .OrderByDescending(attempt => attempt.StartedAtUtc)
            .FirstOrDefault();

        if (latestAttempt is not null)
        {
            latestAttempt.Status = stopReason == RunStopReasons.Stalled
                ? RunStatusNames.Stalled
                : RunStatusNames.CanceledByReconciliation;
            latestAttempt.Error = stopReason;
            latestAttempt.CompletedAtUtc = nowUtc;
        }

        if (stopReason == RunStopReasons.Stalled)
        {
            run.Status = RunStatusNames.Retrying;
            run.CurrentRetryAttempt = (run.CurrentRetryAttempt ?? 0) + 1;
            await UpsertRetryEntryAsync(
                run,
                instanceId,
                run.CurrentRetryAttempt.Value,
                RetryDelayTypes.Backoff,
                "stall timeout exceeded",
                nowUtc.AddMilliseconds(ComputeBackoffMs(run.CurrentRetryAttempt.Value, maxRetryBackoffMs)),
                maxRetryBackoffMs,
                cancellationToken);
        }
        else
        {
            run.Status = RunStatusNames.CanceledByReconciliation;
            run.CompletedAtUtc = nowUtc;

            var retryEntry = await dbContext.RetryQueue.SingleOrDefaultAsync(
                retry => retry.IssueId == run.IssueId,
                cancellationToken);
            if (retryEntry is not null)
            {
                dbContext.RetryQueue.Remove(retryEntry);
            }

            await coordinationStore.ReleaseIssueClaimAsync(
                run.IssueId,
                instanceId,
                RunStatusNames.CanceledByReconciliation,
                cancellationToken);

            if (cleanupWorkspace)
            {
                var workflowDefinition = await workflowDefinitionProvider.GetCurrentAsync(cancellationToken);
                await CleanupTerminalIssueAsync(run.IssueId, run.IssueIdentifier,
                    workflowDefinition, instanceId, cancellationToken);
            }
        }
    }

    private async Task UpsertRetryEntryAsync(
        RunEntity run,
        string instanceId,
        int attempt,
        string delayType,
        string error,
        DateTimeOffset dueAtUtc,
        int maxRetryBackoffMs,
        CancellationToken cancellationToken)
    {
        var retryEntry = await dbContext.RetryQueue.SingleOrDefaultAsync(
            entry => entry.IssueId == run.IssueId,
            cancellationToken);
        if (retryEntry is null)
        {
            dbContext.RetryQueue.Add(new RetryQueueEntity
            {
                IssueId = run.IssueId,
                IssueIdentifier = run.IssueIdentifier,
                RunId = run.Id,
                OwnerInstanceId = instanceId,
                Attempt = attempt,
                DueAtUtc = dueAtUtc,
                DelayType = delayType,
                Error = error,
                MaxBackoffMs = maxRetryBackoffMs,
                CreatedAtUtc = timeProvider.GetUtcNow(),
                UpdatedAtUtc = timeProvider.GetUtcNow()
            });
        }
        else
        {
            retryEntry.OwnerInstanceId = instanceId;
            retryEntry.Attempt = attempt;
            retryEntry.DueAtUtc = dueAtUtc;
            retryEntry.DelayType = delayType;
            retryEntry.Error = error;
            retryEntry.MaxBackoffMs = maxRetryBackoffMs;
            retryEntry.UpdatedAtUtc = timeProvider.GetUtcNow();
        }
    }

}
