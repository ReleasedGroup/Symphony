using System.Threading.Channels;
using Microsoft.EntityFrameworkCore;
using Microsoft.Data.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Host.Services;

// Only Symphony's application categories enter the journal. Database and request logging
// stay on the normal providers, so a journal write cannot recirculate through this sink.
internal sealed class HostLogWriter(IServiceScopeFactory scopes) : BackgroundService, ILoggerProvider
{
    private readonly Channel<EventLogEntity> queue = Channel.CreateBounded<EventLogEntity>(
        new BoundedChannelOptions(1024) { SingleReader = true, FullMode = BoundedChannelFullMode.Wait });
    private int dropped;

    public ILogger CreateLogger(string categoryName) => new Sink(this, categoryName);

    private sealed class Sink(HostLogWriter writer, string category) : ILogger
    {
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public bool IsEnabled(LogLevel level) => level is >= LogLevel.Trace and < LogLevel.None &&
            category.StartsWith("Symphony.", StringComparison.Ordinal);

        public void Log<TState>(LogLevel level, EventId id, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
        {
            if (!IsEnabled(level)) return;
            var message = LogRoutes.Safe(formatter(state, null)) ?? "";
            if (exception is not null) message += $" ({exception.GetType().Name})";
            var fields = state as IEnumerable<KeyValuePair<string, object?>>;
            var entry = new EventLogEntity
            {
                EventName = id.Name ?? category.Split('.').Last(),
                Level = level.ToString(), Message = message[..Math.Min(2000, message.Length)],
                OccurredAtUtc = DateTimeOffset.UtcNow,
                IssueIdentifier = LogRoutes.Safe(fields?.FirstOrDefault(p => p.Key == "IssueIdentifier").Value?.ToString()),
                RunId = LogRoutes.Safe(fields?.FirstOrDefault(p => p.Key == "RunId").Value?.ToString())
            };
            if (!writer.queue.Writer.TryWrite(entry)) Interlocked.Increment(ref writer.dropped);
        }
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        var batch = new List<EventLogEntity>(128);
        using var diagnostics = scopes.CreateScope();
        // This category is deliberately outside the capture filter.
        var fallback = diagnostics.ServiceProvider.GetRequiredService<ILoggerFactory>().CreateLogger("SymphonyJournal");
        bool unavailable = false;
        while (await queue.Reader.WaitToReadAsync(stoppingToken))
        {
            while (batch.Count < 128 && queue.Reader.TryRead(out var entry)) batch.Add(entry);
            int lost = Interlocked.Exchange(ref dropped, 0);
            if (lost > 0) batch.Add(new() { EventName = "log_buffer_full", Level = "Warning",
                Message = $"{lost} host log records exceeded the capture buffer.", OccurredAtUtc = DateTimeOffset.UtcNow });
            while (batch.Count > 0)
            {
                try
                {
                    await using var scope = scopes.CreateAsyncScope();
                    var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
                    db.EventLog.AddRange(batch);
                    await db.SaveChangesAsync(stoppingToken);
                    batch.Clear();
                    unavailable = false;
                }
                catch (Exception ex) when (!stoppingToken.IsCancellationRequested && ex is DbUpdateException or SqliteException or IOException)
                {
                    if (!unavailable)
                        fallback.LogWarning("The SQLite journal is unavailable ({Failure}). Host log capture will retry.", ex.GetType().Name);
                    unavailable = true;
                    await Task.Delay(TimeSpan.FromSeconds(2), stoppingToken);
                }
            }
        }
    }

    public override async Task StopAsync(CancellationToken cancellationToken)
    {
        queue.Writer.TryComplete();
        if (ExecuteTask is not null)
        {
            using var flush = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            flush.CancelAfter(TimeSpan.FromSeconds(3));
            try { await ExecuteTask.WaitAsync(flush.Token); }
            catch (OperationCanceledException) when (flush.IsCancellationRequested) { }
        }
        await base.StopAsync(cancellationToken);
    }
}
