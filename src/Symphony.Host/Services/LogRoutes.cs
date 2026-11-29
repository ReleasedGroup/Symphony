using System.Globalization;
using System.Net.Mime;
using System.Text.Json;
using Microsoft.EntityFrameworkCore;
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
            var records = await filter.Apply(db).Where(row => row.Id <= cursor)
                .OrderByDescending(row => row.Id).Take(PageSize).ToListAsync(ct);
            return Results.Ok(new { cursor, entries = records.Select(Present) });
        });
        routes.MapGet("/stream", Stream);
        routes.MapGet("/export", Export);
    }

    private sealed record Filter(string Level, string Search)
    {
        internal static bool TryRead(HttpRequest request, out Filter filter)
        {
            filter = new(request.Query["level"].ToString(), request.Query["q"].ToString().Trim());
            return filter.Search.Length <= 160 && (filter.Level.Length == 0 ||
                (Enum.TryParse<LogLevel>(filter.Level, true, out var level) &&
                 level != LogLevel.None && string.Equals(level.ToString(), filter.Level, StringComparison.OrdinalIgnoreCase)));
        }

        internal IQueryable<EventLogEntity> Apply(SymphonyDbContext db)
        {
            var rows = db.EventLog.AsNoTracking();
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

    private static IResult BadFilter() => Results.BadRequest(new { error = new { message = "Choose a log level and a search term of up to 160 characters." } });
    private static Task<long> HighWatermark(SymphonyDbContext db, CancellationToken ct) =>
        db.EventLog.Select(row => row.Id).DefaultIfEmpty().MaxAsync(ct);

    private static object Present(EventLogEntity row) => new
    {
        row.Id, at = row.OccurredAtUtc, row.Level, @event = Safe(row.EventName), message = Safe(row.Message),
        issue = Safe(row.IssueIdentifier), run = Safe(row.RunId), session = Safe(row.SessionId)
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
            var rows = await filter.Apply(db).Where(row => row.Id > cursor).OrderBy(row => row.Id).Take(PageSize).ToListAsync(ct);
            foreach (var row in rows)
            {
                await response.WriteAsync($"id: {row.Id}\ndata: {JsonSerializer.Serialize(Present(row), Json)}\n\n", ct);
                cursor = row.Id;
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
        long end = await HighWatermark(db, ct);
        context.Response.ContentType = "application/x-ndjson; charset=utf-8";
        context.Response.Headers.ContentDisposition = new ContentDisposition
        {
            FileName = $"symphony-logs-{DateTime.UtcNow:yyyyMMdd-HHmmss}.ndjson"
        }.ToString();
        long cursor = 0;
        while (cursor < end)
        {
            var rows = await filter.Apply(db).Where(row => row.Id > cursor && row.Id <= end)
                .OrderBy(row => row.Id).Take(PageSize).ToListAsync(ct);
            if (rows.Count == 0) break;
            foreach (var row in rows)
                await context.Response.WriteAsync(JsonSerializer.Serialize(Present(row), Json) + "\n", ct);
            cursor = rows[^1].Id;
        }
        return Results.Empty;
    }
}
