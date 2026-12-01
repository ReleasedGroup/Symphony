using System.Data.Common;
using System.Net;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore.Diagnostics;
using Microsoft.Extensions.DependencyInjection;
using Symphony.Host.Services;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Integration.Tests;

public class ControlRoomTests
{
    [Fact]
    [Trait("Spec", "17.6")]
    public async Task UsageSnapshotStaysConsistentDuringTerminalCleanup()
    {
        var dir = Directory.CreateTempSubdirectory();
        try
        {
            var connection = $"Data Source={Path.Combine(dir.FullName, "usage.db")};Cache=Private;Pooling=False;Default Timeout=3";
            var options = new DbContextOptionsBuilder<SymphonyDbContext>().UseSqlite(connection);
            await using var writer = new SymphonyDbContext(options.Options);
            await writer.Database.MigrateAsync();
            await writer.Database.ExecuteSqlRawAsync("PRAGMA journal_mode=WAL");
            var at = DateTimeOffset.UtcNow;
            writer.Runs.Add(new RunEntity { Id = "r", IssueId = "i", IssueIdentifier = "#1", Status = "completed", TotalTokens = 120 });
            writer.RunAttempts.Add(new RunAttemptEntity { Id = "a", RunId = "r", IssueId = "i", Status = "completed",
                StartedAtUtc = at.AddMinutes(-1), CompletedAtUtc = at });
            var quota = new EventLogEntity { EventName = "rate_limits_updated", DataJson = """{"remaining":42}""", OccurredAtUtc = at };
            writer.EventLog.Add(quota);
            await writer.SaveChangesAsync();

            async Task Retire(CancellationToken ct)
            {
                await using var transaction = await writer.Database.BeginTransactionAsync(ct);
                await writer.RuntimeTotals.ExecuteUpdateAsync(set => set.SetProperty(x => x.TotalTokens, 120L)
                    .SetProperty(x => x.SecondsRunning, 60d).SetProperty(x => x.RateLimitsJson, quota.DataJson)
                    .SetProperty(x => x.RateLimitsEventId, quota.Id), ct);
                await writer.RunAttempts.ExecuteDeleteAsync(ct);
                await writer.Runs.ExecuteDeleteAsync(ct);
                await writer.EventLog.ExecuteDeleteAsync(ct);
                await transaction.CommitAsync(ct);
            }
            var retire = new RetireBeforeAttemptRead(Retire);
            await using var reader = new SymphonyDbContext(options.AddInterceptors(retire).Options);
            var runtime = new RuntimeStateService(reader, TimeProvider.System);
            var during = JsonSerializer.SerializeToElement(await runtime.GetStateAsync(default));
            var after = JsonSerializer.SerializeToElement(await runtime.GetStateAsync(default));
            Assert.True(retire.Retired);
            foreach (var state in new[] { during, after })
            {
                Assert.Equal(120, state.GetProperty("codex_totals").GetProperty("total_tokens").GetInt64());
                Assert.Equal(60d, state.GetProperty("codex_totals").GetProperty("seconds_running").GetDouble());
                Assert.Equal(42, state.GetProperty("rate_limits").GetProperty("remaining").GetInt32());
            }
            Assert.Equal(at, during.GetProperty("rate_limits_reported_at").GetDateTimeOffset());
            Assert.Equal(JsonValueKind.Null, after.GetProperty("rate_limits_reported_at").ValueKind);
        }
        finally { dir.Delete(true); }
    }

    private sealed class RetireBeforeAttemptRead(Func<CancellationToken, Task> retire) : DbCommandInterceptor
    {
        public bool Retired { get; private set; }

        public override async ValueTask<InterceptionResult<DbDataReader>> ReaderExecutingAsync(DbCommand command,
            CommandEventData eventData, InterceptionResult<DbDataReader> result, CancellationToken cancellationToken = default)
        {
            if (!Retired && command.CommandText.Contains("FROM \"run_attempts\"", StringComparison.Ordinal))
            {
                Retired = true;
                await retire(cancellationToken);
            }
            return result;
        }
    }

    [Theory]
    [InlineData(true, "[mcp_servers.remote.http_headers]\nAuthorization = \"private-header-value\"\n")]
    [InlineData(true, "[[profiles.extra]]\napi_key = \"private-header-value\"\n")]
    [InlineData(false, "{\"KeyVault\":{\"ClientSecret\":\"private-header-value\"}}")]
    public void SecretPlaceholdersPreserveOnlyTheirOriginalField(bool toml, string source)
    {
        var config = new ConfigText(source, toml);
        var (masked, hasSecret) = config.Mask();
        Assert.True(hasSecret);
        Assert.DoesNotContain("private-header-value", masked);
        Assert.Contains(ConfigText.KeepSecret, masked);
        var restored = new ConfigText(masked, toml).RestoreFrom(new(source, toml));
        Assert.Contains("private-header-value", restored);
        string moved = toml ? $"other = \"{ConfigText.KeepSecret}\"" : $"{{\"other\":\"{ConfigText.KeepSecret}\"}}";
        Assert.Throws<InvalidDataException>(() => new ConfigText(moved, toml).RestoreFrom(new(source, toml)));
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public void MaskedTomlRetainsOperatorCommentsAndRestoresTheCredential()
    {
        const string source = "# Managed by the operator\n[mcp_servers.docs.http_headers]\nAuthorization = 'fixture-credential' # service access\n";
        var original = new ConfigText(source, true);
        var (masked, _) = original.Mask();
        Assert.DoesNotContain("fixture-credential", masked);
        Assert.Contains("# Managed by the operator", masked);
        Assert.Contains("# service access", masked);
        var restored = new ConfigText(masked, true).RestoreFrom(original);
        Assert.Contains("fixture-credential", restored);
        Assert.Contains("# Managed by the operator", restored);
        Assert.Contains("# service access", restored);
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public void InvalidTomlReportsTheLineWithoutEchoingASecret()
    {
        const string source = "api_key = 'fixture-secret'\napi_key = 'different-fixture-secret'\n";
        var error = Assert.Throws<InvalidDataException>(() => new ConfigText(source, true));
        Assert.Equal("Invalid TOML on line 2.", error.Message);
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public async Task HostEditsValidateWithoutWritingAndFenceConcurrentSaves()
    {
        var dir = Directory.CreateTempSubdirectory();
        try
        {
            var builder = WebApplication.CreateBuilder(new WebApplicationOptions { ContentRootPath = dir.FullName });
            var files = new InstanceConfigFiles(builder.Environment, builder.Configuration);
            var path = Path.Combine(dir.FullName, "appsettings.json");
            const string first = "{\"Orchestration\":{\"LeaseTtlSeconds\":100}}";
            await File.WriteAllTextAsync(path, first);
            var get = (Microsoft.AspNetCore.Http.IValueHttpResult)await files.Access("host", null, false, default);
            var doc = Assert.IsType<InstanceConfigFiles.Document>(get.Value);
            var next = new InstanceConfigFiles.Edit(first.Replace("100", "150"), doc.Revision);
            int? Status(Microsoft.AspNetCore.Http.IResult result) => ((Microsoft.AspNetCore.Http.IStatusCodeHttpResult)result).StatusCode;
            Assert.Equal(400, Status(await files.Access("host", next with { Text = first.Replace("100", "2") }, true, default)));
            Assert.Equal(428, Status(await files.Access("host", next with { ExpectedRevision = null }, true, default)));
            Assert.Equal(200, Status(await files.Access("host", next, false, default)));
            Assert.Equal(first, await File.ReadAllTextAsync(path));
            var writes = await Task.WhenAll(files.Access("host", next, true, default),
                files.Access("host", next with { Text = first.Replace("100", "175") }, true, default));
            Assert.Equal([200, 409], writes.Select(Status).Order().ToArray());
            Assert.Contains(await File.ReadAllTextAsync(path), new[] { next.Text, first.Replace("100", "175") });
            Assert.Equal(404, Status(await files.Access("../auth.json", null, false, default)));
            await File.WriteAllTextAsync(path, "{\"ClientSecret\":\"unparseable-secret");
            var broken = (Microsoft.AspNetCore.Http.IValueHttpResult)await files.Access("host", null, false, default);
            var repair = Assert.IsType<InstanceConfigFiles.Document>(broken.Value);
            Assert.Empty(repair.Text);
            Assert.NotNull(repair.ValidationError);
            Assert.Equal(200, Status(await files.Access("host", new(first, repair.Revision), true, default)));
        }
        finally { dir.Delete(true); }
    }

    [Fact]
    [Trait("Spec", "17.6")]
    public async Task HostJournalSurvivesAnUnavailableSinkAndRetriesTheBufferedRecord()
    {
        var dir = Directory.CreateTempSubdirectory();
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var ct = timeout.Token;
        try
        {
            var builder = WebApplication.CreateBuilder();
            builder.Services.AddDbContext<SymphonyDbContext>(o => o.UseSqlite("Data Source=" + Path.Combine(dir.FullName, "late.db")));
            await using var app = builder.Build();
            using var writer = new HostLogWriter(app.Services.GetRequiredService<IServiceScopeFactory>());
            await writer.StartAsync(ct);
            // The database exists before its schema. The first attempted batch must survive that error.
            var capture = writer.CreateLogger("Symphony.Host.Fixture");
            Microsoft.Extensions.Logging.LoggerExtensions.LogInformation(capture, "Journal recovery fixture.");
            await using var scope = app.Services.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
            while (!File.Exists(Path.Combine(dir.FullName, "late.db"))) await Task.Delay(20, ct);
            await db.Database.MigrateAsync(ct);
            while (!await db.EventLog.AnyAsync(e => e.Message == "Journal recovery fixture.", ct)) await Task.Delay(50, ct);
            await writer.StopAsync(ct);
        }
        finally { Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools(); dir.Delete(true); }
    }

    [Fact]
    [Trait("Spec", "17.6")]
    public async Task LiveJournalResumesFromLastEventIdAndExportsOnlyMatchingRedactedRecords()
    {
        const string origin = "https://operator.example";
        var proof = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        var dir = Directory.CreateTempSubdirectory();
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var ct = timeout.Token;
        try
        {
            var builder = WebApplication.CreateBuilder();
            builder.WebHost.UseUrls("http://127.0.0.1:0");
            builder.Services.AddDbContext<SymphonyDbContext>(o => o.UseSqlite("Data Source=" + Path.Combine(dir.FullName, "events.db")));
            builder.Services.AddSingleton(new MarketplaceGateway(origin,
                Convert.ToHexString(SHA256.HashData(Encoding.ASCII.GetBytes(proof)))));
            await using var app = builder.Build();
            LogRoutes.Map(app);
            await using var scope = app.Services.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
            await db.Database.MigrateAsync(ct);
            async Task<long> Append(string level, string message, string issue = "EX-1")
            {
                var entry = new EventLogEntity { Level = level, IssueIdentifier = issue, EventName = "test_event",
                    Message = message, DataJson = "{\"private\":\"raw-protocol\"}", OccurredAtUtc = DateTimeOffset.UtcNow };
                db.EventLog.Add(entry); await db.SaveChangesAsync(ct); return entry.Id;
            }
            long before = await Append("Warning", "first");
            await Append("Warning", "retry for a different issue", "EX-10");
            long after = await Append("Information", "ignored");
            await app.StartAsync(ct);
            var addresses = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!;
            using var client = new HttpClient { BaseAddress = new Uri(addresses.Addresses.Single()) };
            Assert.Equal(HttpStatusCode.Forbidden, (await client.GetAsync("/api/v1/logs/export", ct)).StatusCode);
            client.DefaultRequestHeaders.Add("X-Symphony-Options-Proof", proof);
            using var snapshot = await client.GetFromJsonAsync<JsonDocument>("/api/v1/logs?level=Warning&issue=EX-1", ct);
            Assert.Equal(after, snapshot!.RootElement.GetProperty("cursor").GetInt64());
            Assert.Single(snapshot.RootElement.GetProperty("entries").EnumerateArray());
            using var request = new HttpRequestMessage(HttpMethod.Get, "/api/v1/logs/stream?after=0&level=warning&issue=EX-1");
            request.Headers.Add("Last-Event-ID", before.ToString());
            using var response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
            Assert.Equal("text/event-stream", response.Content.Headers.ContentType?.MediaType);
            long id = await Append("Warning", "retry Authorization: Bearer secret123");
            using (var reader = new StreamReader(await response.Content.ReadAsStreamAsync(ct)))
            {
                string? line;
                do
                {
                    line = await reader.ReadLineAsync(ct);
                    Assert.NotEqual($"id: {before}", line);
                    Assert.DoesNotContain("different issue", line ?? "");
                } while (line is not null && line != $"id: {id}");
                Assert.Equal($"id: {id}", line);
                var data = await reader.ReadLineAsync(ct);
                Assert.Contains("retry", data); Assert.DoesNotContain("secret123", data);
            }
            response.Dispose();
            using var export = await client.GetAsync("/api/v1/logs/export?q=retry&level=Warning&issue=EX-1", ct);
            Assert.EndsWith(".ndjson", export.Content.Headers.ContentDisposition?.FileName?.Trim('"'));
            var lines = (await export.Content.ReadAsStringAsync(ct)).Split('\n', StringSplitOptions.RemoveEmptyEntries);
            Assert.Single(lines); Assert.DoesNotContain("raw-protocol", lines[0]); Assert.DoesNotContain("secret123", lines[0]);
            using var saved = JsonDocument.Parse(lines[0]); Assert.Equal(id, saved.RootElement.GetProperty("id").GetInt64());
            Assert.Equal(HttpStatusCode.BadRequest, (await client.GetAsync("/api/v1/logs/stream?after=-5", ct)).StatusCode);
            Assert.Equal(HttpStatusCode.BadRequest, (await client.GetAsync("/api/v1/logs?issue=" + new string('x', 201), ct)).StatusCode);
            Assert.Equal("", await client.GetStringAsync("/api/v1/logs/export?q=no-such-message", ct));
            await AssertEventDetailFiltersAsync(db, client, ct);
            await app.StopAsync(ct);
        }
        finally { Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools(); dir.Delete(true); }
    }

    private static async Task AssertEventDetailFiltersAsync(SymphonyDbContext db, HttpClient client, CancellationToken ct)
    {
        EventLogEntity Add(string name, string level = "Information", string? message = null, string issue = "#32")
        {
            var row = new EventLogEntity { IssueIdentifier = issue, EventName = name, Level = level,
                Message = message ?? name, OccurredAtUtc = DateTimeOffset.UtcNow };
            db.EventLog.Add(row);
            return row;
        }

        var dispatched = Add("issue_dispatched");
        var started = Add("turn/started", message: "Started reviewing the pull request.");
        var completed = Add("item/completed", message: "Finished reviewing the issue.");
        var warning = Add("thread/status/changed", "wArNiNg", "Connection interrupted.");
        var completionError = Add("item/completed", "Error", "The build failed.");
        EventLogEntity Completion(object item, string message = "")
        {
            var row = Add("item/completed", message: message);
            row.DataJson = JsonSerializer.Serialize(new { @params = new { item } });
            return row;
        }
        var failed = Completion(new { type = "mcpToolCall", server = "symphony_workspace", tool = "read_file", status = "failed" });
        var toolError = Completion(new { type = "mcpToolCall", server = "symphony_workspace", tool = "read_file",
            status = "completed", result = new { isError = true } });
        var check = Completion(new { type = "mcpToolCall", server = "symphony_workspace", tool = "run_check", status = "completed" });
        var externalTool = Completion(new { type = "mcpToolCall", server = "custom_mcp", tool = "read_file", status = "completed" });
        var legacy = Add("item/completed", message: "");
        legacy.DataJson = "invalid historical payload";
        Completion(new { type = "mcpToolCall", server = "custom_mcp", tool = "read_file", status = "completed" }, "item/completed");
        Add("turn/started", message: "TURN/STARTED");
        Add("item/completed", "Warning");
        Completion(new { type = "reasoning" });
        Completion(new { type = "mcpToolCall", server = "symphony_workspace", tool = "read_file", status = "completed" });
        Add("issue_dispatched", issue: "#320");
        Add("other_message", message: "\t\r\n ");
        Add("diagnostic", "Debug");
        string[] minor = ["thread/status/changed", "item/agentMessage/delta", "RaTe_LiMiTs_UpDaTeD",
            "account/rateLimits/updated", "thread/tokenUsage/updated", "item/commandExecution/outputDelta",
            "serverRequest/resolved", "item/started", "approval_auto_approved", "item/completed", "turn/started"];
        for (var i = 0; i < 205; i++) Add(minor[i % minor.Length]);
        await db.SaveChangesAsync(ct);

        const string issueFilter = "issue=%2332";
        using var significant = await client.GetFromJsonAsync<JsonDocument>("/api/v1/logs?" + issueFilter, ct);
        long[] significantIds = [legacy.Id, externalTool.Id, check.Id, toolError.Id, failed.Id,
            completionError.Id, warning.Id, completed.Id, started.Id, dispatched.Id];
        Assert.Equal(significantIds, significant!.RootElement.GetProperty("entries")
            .EnumerateArray().Select(e => e.GetProperty("id").GetInt64()).ToArray());
        using var all = await client.GetFromJsonAsync<JsonDocument>("/api/v1/logs?detail=all&" + issueFilter, ct);
        var raw = all!.RootElement.GetProperty("entries").EnumerateArray().ToArray();
        Assert.Equal(200, raw.Length);
        Assert.All(raw, e => Assert.Equal("#32", e.GetProperty("issue").GetString()));
        foreach (var name in new[] { "item/completed", "turn/started" })
            Assert.Contains(raw, e => e.GetProperty("event").GetString() == name && e.GetProperty("message").GetString() == name);

        static long ExportedId(string line)
        {
            using var entry = JsonDocument.Parse(line);
            return entry.RootElement.GetProperty("id").GetInt64();
        }
        var exported = await client.GetStringAsync("/api/v1/logs/export?detail=significant&" + issueFilter, ct);
        Assert.Equal(significantIds.Reverse(), exported.Split('\n', StringSplitOptions.RemoveEmptyEntries).Select(ExportedId));
        var fullExport = await client.GetStringAsync("/api/v1/logs/export?detail=all&" + issueFilter, ct);
        var allIds = await db.EventLog.Where(row => row.IssueIdentifier == "#32")
            .OrderBy(row => row.Id).Select(row => row.Id).ToListAsync(ct);
        Assert.Equal(allIds, fullExport.Split('\n', StringSplitOptions.RemoveEmptyEntries).Select(ExportedId));
        foreach (var route in new[] { "", "/stream", "/export" })
            Assert.Equal(HttpStatusCode.BadRequest, (await client.GetAsync($"/api/v1/logs{route}?detail=unknown", ct)).StatusCode);

        var cursor = significant.RootElement.GetProperty("cursor").GetInt64();
        var hidden = new[] { Add("rate_limits_updated"), Add("item/completed"), Add("turn/started") };
        await db.SaveChangesAsync(ct);
        using var stream = await client.GetAsync($"/api/v1/logs/stream?{issueFilter}&after={cursor}",
            HttpCompletionOption.ResponseHeadersRead, ct);
        using var reader = new StreamReader(await stream.Content.ReadAsStreamAsync(ct));
        string? line;
        do
        {
            line = await reader.ReadLineAsync(ct);
            Assert.NotNull(line);
            Assert.DoesNotContain(hidden, row => line == $"id: {row.Id}");
        } while (line != "event: cursor");
        Assert.Equal($"id: {hidden[^1].Id}", await reader.ReadLineAsync(ct));
        var failure = Add("turn_failed", "Error", "Worker failed.");
        await db.SaveChangesAsync(ct);
        do { line = await reader.ReadLineAsync(ct); Assert.NotNull(line); } while (line != $"id: {failure.Id}");
        Assert.Contains("turn_failed", await reader.ReadLineAsync(ct));

        using var rawStream = await client.GetAsync($"/api/v1/logs/stream?detail=all&{issueFilter}&after={cursor}",
            HttpCompletionOption.ResponseHeadersRead, ct);
        using var rawReader = new StreamReader(await rawStream.Content.ReadAsStreamAsync(ct));
        foreach (var row in hidden)
        {
            do { line = await rawReader.ReadLineAsync(ct); Assert.NotNull(line); } while (line != $"id: {row.Id}");
            Assert.Contains(row.EventName, await rawReader.ReadLineAsync(ct));
        }
    }
}
