using System.Globalization;
using System.Net.Mime;
using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.Data.Sqlite;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Host.Services;

internal static class LogRoutes
{
    private const int PageSize = 200;
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);

    internal static void Map(WebApplication app)
    {
        var routes = app.MapGroup("/api/v1/logs").AddEndpointFilter(OperatorAccess.Filter);
        routes.MapGet("", async (HttpContext context, SymphonyDbContext db, CancellationToken ct) =>
        {
            if (!Filter.TryRead(context.Request, out var filter)) return BadFilter();
            var cursor = await HighWatermark(db, ct);
            var records = await Records(filter.Apply(db).Where(row => row.Id <= cursor)
                .OrderByDescending(row => row.Id).Take(PageSize)).ToListAsync(ct);
            return Results.Ok(new { cursor, entries = records.Select(Present) });
        });
        routes.MapGet("/stream", Stream);
        routes.MapGet("/export", Export);
    }

    private sealed record Filter(string Level, string Search, string Issue, string Detail)
    {
        internal static bool TryRead(HttpRequest request, out Filter filter)
        {
            filter = new(request.Query["level"].ToString(), request.Query["q"].ToString().Trim(),
                request.Query["issue"].ToString().Trim(), request.Query["detail"].ToString());
            return (filter.Detail is "" or "significant" or "all") &&
                filter.Issue.Length <= 200 && filter.Search.Length <= 160 && (filter.Level.Length == 0 ||
                (Enum.TryParse<LogLevel>(filter.Level, true, out var level) &&
                 level != LogLevel.None && string.Equals(level.ToString(), filter.Level, StringComparison.OrdinalIgnoreCase)));
        }

        internal IQueryable<EventLogEntity> Apply(SymphonyDbContext db)
        {
            var rows = Detail == "all" ? db.EventLog.AsNoTracking() : DashboardEventPresentation.Significant(db);
            if (Issue.Length > 0)
                rows = rows.Where(row => row.IssueIdentifier == Issue);
            if (Level.Length > 0)
                rows = rows.Where(row => EF.Functions.Collate(row.Level, "NOCASE") == Level);
            if (Search.Length > 0)
            {
                var term = Search.ToLowerInvariant();
                rows = rows.Where(row => row.Message.ToLower().Contains(term) || row.EventName.ToLower().Contains(term) ||
                    (row.IssueIdentifier != null && row.IssueIdentifier.ToLower().Contains(term)));
            }
            return rows;
        }
    }

    private static IResult BadFilter() => Results.BadRequest(new { error = new { message = "Choose significant or all for detail, a valid log level, a search term up to 160 characters and an issue identifier up to 200 characters." } });
    private static async Task<long> HighWatermark(SymphonyDbContext db, CancellationToken ct) =>
        await db.EventLog.MaxAsync(row => (long?)row.Id, ct) ?? 0;

    private sealed record LogRecord(long Id, DateTimeOffset At, string Level, string Event, string Message,
        string? Issue, string? Run, string? Session);

    // The log feed never needs to load private protocol blobs, even for a full export.
    private static IQueryable<LogRecord> Records(IQueryable<EventLogEntity> query) =>
        query.Select(row => new LogRecord(row.Id, row.OccurredAtUtc, row.Level, row.EventName, row.Message,
            row.IssueIdentifier, row.RunId, row.SessionId));

    private static LogRecord Present(LogRecord row) => row with
    {
        Event = Safe(row.Event)!, Message = Safe(row.Message)!, Issue = Safe(row.Issue),
        Run = Safe(row.Run), Session = Safe(row.Session)
    };

    internal static string? Safe(string? text) => SecretRedactor.Redact(text, Environment.GetEnvironmentVariable("OPENAI_API_KEY"),
        Environment.GetEnvironmentVariable("GITHUB_TOKEN"), Environment.GetEnvironmentVariable("MARKETPLACE_LEASE_KEY"));

    private static async Task<IResult> Stream(HttpContext context, SymphonyDbContext db, CancellationToken ct)
    {
        if (!Filter.TryRead(context.Request, out var filter)) return BadFilter();
        // A native EventSource reconnects with Last-Event-ID; the query cursor bridges the initial snapshot.
        var start = context.Request.Headers["Last-Event-ID"].FirstOrDefault() ?? context.Request.Query["after"].FirstOrDefault();
        long cursor = 0;
        if (start is not null && (!long.TryParse(start, NumberStyles.None, CultureInfo.InvariantCulture, out cursor) || cursor < 0))
            return Results.BadRequest(new { error = new { message = "The log cursor must be a nonnegative integer." } });
        if (start is null) cursor = await HighWatermark(db, ct);
        var response = context.Response;
        response.ContentType = "text/event-stream";
        response.Headers["X-Accel-Buffering"] = "no";
        await response.WriteAsync("retry: 2000\n: connected\n\n", ct);
        await response.Body.FlushAsync(ct);
        int idle = 0;
        while (!ct.IsCancellationRequested)
        {
            var end = await HighWatermark(db, ct);
            var rows = end <= cursor ? [] : await Records(filter.Apply(db).Where(row => row.Id > cursor && row.Id <= end)
                .OrderBy(row => row.Id).Take(PageSize)).ToListAsync(ct);
            foreach (var row in rows)
            {
                await response.WriteAsync($"id: {row.Id}\ndata: {JsonSerializer.Serialize(Present(row), Json)}\n\n", ct);
                cursor = row.Id;
            }
            if (rows.Count < PageSize && cursor < end)
            {
                // Advance over nonmatching records too. EventSource retains the ID and
                // filtered clients avoid rescanning a long unmatched tail every second.
                cursor = end;
                await response.WriteAsync($"event: cursor\nid: {cursor}\ndata: {{}}\n\n", ct);
                await response.Body.FlushAsync(ct);
            }
            if (rows.Count > 0 || ++idle >= 15)
            {
                if (rows.Count == 0) await response.WriteAsync(": heartbeat\n\n", ct);
                await response.Body.FlushAsync(ct);
                idle = 0;
            }
            if (rows.Count < PageSize) await Task.Delay(TimeSpan.FromSeconds(1), ct);
        }
        return Results.Empty;
    }

    private static async Task<IResult> Export(HttpContext context, SymphonyDbContext db, CancellationToken ct)
    {
        if (!Filter.TryRead(context.Request, out var filter)) return BadFilter();
        // A deferred SQLite read transaction fixes the export snapshot even if a terminal
        // issue is purged between pages. Under WAL, appenders can keep writing.
        await db.Database.OpenConnectionAsync(ct);
        await using var snapshot = ((SqliteConnection)db.Database.GetDbConnection()).BeginTransaction(deferred: true);
        await using var enlisted = await db.Database.UseTransactionAsync(snapshot, ct);
        long end = await HighWatermark(db, ct);
        context.Response.ContentType = "application/x-ndjson; charset=utf-8";
        context.Response.Headers.ContentDisposition = new ContentDisposition
        {
            FileName = $"symphony-logs-{DateTime.UtcNow:yyyyMMdd-HHmmss}.ndjson"
        }.ToString();
        long cursor = 0;
        while (cursor < end)
        {
            var rows = await Records(filter.Apply(db).Where(row => row.Id > cursor && row.Id <= end)
                .OrderBy(row => row.Id).Take(PageSize)).ToListAsync(ct);
            if (rows.Count == 0) break;
            foreach (var row in rows)
                await context.Response.WriteAsync(JsonSerializer.Serialize(Present(row), Json) + "\n", ct);
            cursor = rows[^1].Id;
        }
        await snapshot.CommitAsync(ct);
        return Results.Empty;
    }
}
