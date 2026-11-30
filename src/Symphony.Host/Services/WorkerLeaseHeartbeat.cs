using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;

namespace Symphony.Host.Services;

// Independent of the poll lease: remains alive through worker shutdown, after_run,
// workspace cleanup and final persistence, then is removed as the last durable write.
internal sealed class WorkerLeaseHeartbeat : IAsyncDisposable
{
    private readonly IServiceScopeFactory scopeFactory;
    private readonly IssueExecutionRequest request;
    private readonly TimeProvider clock;
    private readonly CancellationTokenSource workerCancellation;
    private readonly ILogger logger;
    private readonly CancellationTokenSource stop = new();
    private readonly Task heartbeat;
    private long confirmedExpiryTicks;

    private WorkerLeaseHeartbeat(IServiceScopeFactory scopeFactory, IssueExecutionRequest request,
        TimeProvider clock, CancellationTokenSource workerCancellation, ILogger logger, DateTimeOffset confirmedExpiry)
    {
        this.scopeFactory = scopeFactory;
        this.request = request;
        this.clock = clock;
        this.workerCancellation = workerCancellation;
        this.logger = logger;
        confirmedExpiryTicks = confirmedExpiry.UtcTicks;
        var ttl = request.WorkerLeaseTtl ?? TimeSpan.FromMinutes(15);
        var interval = TimeSpan.FromSeconds(Math.Min(10, ttl.TotalSeconds / 3));
        heartbeat = Task.WhenAll(RunAsync(ttl, interval), WatchExpiryAsync(interval));
    }

    public static async Task<WorkerLeaseHeartbeat> StartAsync(IServiceScopeFactory scopeFactory,
        IssueExecutionRequest request, TimeProvider clock, CancellationTokenSource workerCancellation, ILogger logger)
    {
        await using var scope = scopeFactory.CreateAsyncScope();
        var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
        var leaseName = WorkerLeaseNames.ForAttempt(request.RunId, request.AttemptId);
        var lease = await db.InstanceLeases.AsNoTracking().SingleOrDefaultAsync(
            row => row.LeaseName == leaseName, workerCancellation.Token);
        var run = await db.Runs.AsNoTracking().SingleOrDefaultAsync(row => row.Id == request.RunId, workerCancellation.Token);
        if (lease is null || lease.OwnerInstanceId != request.InstanceId || lease.ExpiresAtUtc <= clock.GetUtcNow() ||
            run is null || run.OwnerInstanceId != request.InstanceId)
        {
            throw new InvalidOperationException("Worker lifetime lease is unavailable; refusing to launch the agent.");
        }

        return new WorkerLeaseHeartbeat(scopeFactory, request, clock, workerCancellation, logger, lease.ExpiresAtUtc);
    }

    // SQLite can still be waiting for a lock when the last committed lease expires.
    private async Task WatchExpiryAsync(TimeSpan interval)
    {
        try
        {
            while (!workerCancellation.IsCancellationRequested)
            {
                var now = clock.GetUtcNow().UtcTicks;
                var remaining = Volatile.Read(ref confirmedExpiryTicks) - now;
                if (remaining <= 0)
                {
                    workerCancellation.Cancel();
                    logger.LogWarning("worker_lease_expired for {IssueId} {RunId}. Worker canceled.", request.Issue.Id, request.RunId);
                    return;
                }
                await Task.Delay(TimeSpan.FromTicks(Math.Min(remaining, interval.Ticks)), clock, stop.Token);
            }
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
    }

    private async Task RunAsync(TimeSpan ttl, TimeSpan interval)
    {
        using var timer = new PeriodicTimer(interval, clock);
        var renewalDelayed = false;
        try
        {
            while (await timer.WaitForNextTickAsync(stop.Token))
            {
                try
                {
                    using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
                    timeout.CancelAfter(interval);
                    await using var scope = scopeFactory.CreateAsyncScope();
                    var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
                    await using var transaction = await db.Database.BeginTransactionAsync(timeout.Token);
                    var leaseName = WorkerLeaseNames.ForAttempt(request.RunId, request.AttemptId);
                    var lease = await db.InstanceLeases.SingleOrDefaultAsync(row => row.LeaseName == leaseName, timeout.Token);
                    var now = clock.GetUtcNow();
                    if (lease is null || lease.OwnerInstanceId != request.InstanceId || lease.ExpiresAtUtc <= now)
                    {
                        workerCancellation.Cancel();
                        logger.LogWarning("worker_lease_lost for {IssueId} {RunId}; worker canceled.", request.Issue.Id, request.RunId);
                        return;
                    }

                    lease.UpdatedAtUtc = now;
                    lease.ExpiresAtUtc = now.Add(ttl);
                    var run = await db.Runs.AsNoTracking().SingleOrDefaultAsync(row => row.Id == request.RunId, timeout.Token);
                    await db.SaveChangesAsync(timeout.Token);
                    await transaction.CommitAsync(timeout.Token);
                    // A commit observed after the previous deadline may protect finalization,
                    // but it must not authorize the agent to resume on an expired lease.
                    if (clock.GetUtcNow().UtcTicks < Volatile.Read(ref confirmedExpiryTicks))
                        Volatile.Write(ref confirmedExpiryTicks, lease.ExpiresAtUtc.UtcTicks);
                    renewalDelayed = false;
                    if (run is null || run.OwnerInstanceId != request.InstanceId || run.RequestedStopReason is not null)
                    {
                        workerCancellation.Cancel();
                    }
                }
                catch (OperationCanceledException) when (stop.IsCancellationRequested)
                {
                    break;
                }
                catch (Exception ex) when (ex is OperationCanceledException ||
                    ex.GetBaseException() is SqliteException { SqliteErrorCode: 5 or 6 })
                {
                    if (!renewalDelayed && !workerCancellation.IsCancellationRequested)
                    {
                        logger.LogWarning(ex, "worker_lease_renewal_delayed for {IssueId} {RunId}. Retrying within the confirmed lease.",
                            request.Issue.Id, request.RunId);
                    }
                    renewalDelayed = true;
                }
                catch (Exception ex)
                {
                    if (!workerCancellation.IsCancellationRequested)
                    {
                        workerCancellation.Cancel();
                        logger.LogWarning(ex, "worker_lease_renewal_failed for {IssueId} {RunId}; worker canceled.", request.Issue.Id, request.RunId);
                    }
                    // Continue protecting finalization if database access recovers.
                }
            }
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested)
        {
        }
    }

    public async ValueTask DisposeAsync()
    {
        await stop.CancelAsync();
        await heartbeat;
        stop.Dispose();
    }

    public static async Task ReleaseAsync(IServiceScopeFactory scopeFactory, IssueExecutionRequest request)
    {
        await using var scope = scopeFactory.CreateAsyncScope();
        var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
        var leaseName = WorkerLeaseNames.ForAttempt(request.RunId, request.AttemptId);
        await db.InstanceLeases.Where(row => row.LeaseName == leaseName && row.OwnerInstanceId == request.InstanceId)
            .ExecuteDeleteAsync(CancellationToken.None);
    }
}
