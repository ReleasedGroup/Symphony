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
using Microsoft.Extensions.DependencyInjection;
using Symphony.Host.Services;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Integration.Tests;

public class ControlRoomTests
{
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
            await app.StopAsync(ct);
        }
        finally { Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools(); dir.Delete(true); }
    }
}
