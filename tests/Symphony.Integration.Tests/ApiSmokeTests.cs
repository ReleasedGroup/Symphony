using System.Net;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.TestHost;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Symphony.Core.Abstractions;
using Symphony.Core.Models;
using Symphony.Host;
using Symphony.Host.Services;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Workflows;

namespace Symphony.Integration.Tests;

public sealed class ApiSmokeTests
{
    [Fact]
    [Trait("Spec", "17.6")]
    public async Task ProjectColour_IsSharedByRepositoryAndRejectsStaleOrUnauthorisedWrites()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-colour-{Guid.NewGuid():N}.db");
        var original = await File.ReadAllTextAsync(workflowPath);
        var stderr = new StringWriter();
        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync([workflowPath], stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: RegisterFakeTracker,
                runApplicationAsync: async (app, ct) =>
                {
                    await app.StartAsync(ct);
                    using var client = app.GetTestClient();
                    const string route = "/api/v1/appearance";
                    Task<JsonElement> Read() => client.GetFromJsonAsync<JsonElement>(route, ct);
                    async Task<HttpStatusCode> Set(string projectId, string expectedColour, string primaryColour)
                    {
                        using var response = await client.PutAsJsonAsync(route, new { projectId, expectedColour, primaryColour }, ct);
                        return response.StatusCode;
                    }

                    var first = await Read();
                    var id = first.GetProperty("projectId").GetString()!;
                    Assert.Equal("forest", first.GetProperty("primaryColour").GetString());
                    Assert.True(first.GetProperty("canEdit").GetBoolean());
                    Assert.Equal(10, first.GetProperty("colours").EnumerateArray().Select(c => c.GetProperty("hex").GetString()).Distinct().Count());
                    Assert.Equal(HttpStatusCode.BadRequest, await Set(id, "forest", "#ff0000"));
                    var writes = await Task.WhenAll(Set(id, "forest", "cobalt"), Set(id, "forest", "teal"));
                    Assert.Contains(HttpStatusCode.OK, writes);
                    Assert.Contains(HttpStatusCode.Conflict, writes);
                    var chosen = (await Read()).GetProperty("primaryColour").GetString()!;
                    Assert.Equal(HttpStatusCode.OK, await Set(id, "forest", chosen));
                    Assert.Equal(HttpStatusCode.Conflict, await Set(id, "forest", "rose"));

                    client.DefaultRequestHeaders.Host = "viewer.example";
                    var viewer = await Read();
                    Assert.False(viewer.GetProperty("canEdit").GetBoolean());
                    Assert.Equal(chosen, viewer.GetProperty("primaryColour").GetString());
                    Assert.Equal(HttpStatusCode.Forbidden, await Set(id, chosen, "amber"));
                    client.DefaultRequestHeaders.Host = null;

                    await File.WriteAllTextAsync(workflowPath, original.Replace("repo: symphony", "repo: another-project"), ct);
                    var second = await Read();
                    var other = second.GetProperty("projectId").GetString()!;
                    Assert.NotEqual(id, other);
                    Assert.Equal("forest", second.GetProperty("primaryColour").GetString());
                    Assert.Equal(HttpStatusCode.Conflict, await Set(id, chosen, "plum"));
                    Assert.Equal(HttpStatusCode.OK, await Set(other, "forest", "olive"));
                    await File.WriteAllTextAsync(workflowPath, original.Replace("owner: released", "owner: RELEASED"), ct);
                    var restored = await Read();
                    Assert.Equal(id, restored.GetProperty("projectId").GetString());
                    Assert.Equal(chosen, restored.GetProperty("primaryColour").GetString());
                    await app.StopAsync(ct);
                });
            Assert.True(exitCode == 0, stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(workflowPath);
            TryDeleteFile(dbPath);
        }
    }

    [Fact]
    [Trait("Spec", "17.6")]
    public async Task ProjectColour_MarketplaceOperatorSaveSurvivesHostRestart()
    {
        const string route = "/api/v1/appearance";
        const string origin = "https://preview.example";
        var proof = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        var workflowPath = CreateValidWorkflowPath();
        var directory = Directory.CreateTempSubdirectory();
        using var stderr = new StringWriter();

        async Task WithHost(Func<HttpClient, CancellationToken, Task> check)
        {
            var code = await SymphonyHostApplication.RunCliAsync([workflowPath], stderr,
                configureBuilder: builder =>
                {
                    ConfigureTestServer(builder, Path.Combine(directory.FullName, "symphony.db"));
                    builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
                    {
                        ["MarketplaceReporting:Origin"] = origin,
                        ["MarketplaceReporting:ProofHash"] = Convert.ToHexStringLower(SHA256.HashData(Encoding.ASCII.GetBytes(proof)))
                    });
                }, configureServices: RegisterFakeTracker, runApplicationAsync: async (app, ct) =>
                {
                    await app.StartAsync(ct);
                    using var client = app.GetTestClient();
                    await check(client, ct);
                    await app.StopAsync(ct);
                });
            Assert.True(code == 0, stderr.ToString());
        }

        try
        {
            await WithHost(async (client, ct) =>
            {
                var viewer = await client.GetFromJsonAsync<JsonElement>(route, ct);
                Assert.False(viewer.GetProperty("canEdit").GetBoolean());
                var edit = new { projectId = viewer.GetProperty("projectId").GetString(), expectedColour = "forest", primaryColour = "violet" };
                client.DefaultRequestHeaders.Add("Origin", origin);
                using var missingProof = await client.PutAsJsonAsync(route, edit, ct);
                Assert.Equal(HttpStatusCode.Forbidden, missingProof.StatusCode);
                client.DefaultRequestHeaders.Add("X-Symphony-Options-Proof", proof);
                client.DefaultRequestHeaders.Remove("Origin");
                using var missingOrigin = await client.PutAsJsonAsync(route, edit, ct);
                Assert.Equal(HttpStatusCode.Forbidden, missingOrigin.StatusCode);
                client.DefaultRequestHeaders.Add("Origin", origin);
                var op = await client.GetFromJsonAsync<JsonElement>(route, ct);
                Assert.True(op.GetProperty("canEdit").GetBoolean());
                using var saved = await client.PutAsJsonAsync(route, edit, ct);
                Assert.Equal(HttpStatusCode.OK, saved.StatusCode);
            });
            await WithHost(async (client, ct) =>
            {
                var viewer = await client.GetFromJsonAsync<JsonElement>(route, ct);
                Assert.False(viewer.GetProperty("canEdit").GetBoolean());
                Assert.Equal("violet", viewer.GetProperty("primaryColour").GetString());
            });
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(workflowPath);
            directory.Delete(true);
        }
    }

    [Fact]
    [Trait("Spec", "17.4")]
    public async Task ManagedLeaseEndpoint_ShouldRequireSignedCurrentEpochForResume()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var keyName = $"SYMPHONY_API_LEASE_{Guid.NewGuid():N}";
        var key = Convert.ToBase64String(RandomNumberGenerator.GetBytes(32));
        Environment.SetEnvironmentVariable(keyName, key);
        var stderr = new StringWriter();
        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath], stderr,
                configureBuilder: builder =>
                {
                    ConfigureTestServer(builder, dbPath);
                    builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
                    {
                        ["ManagedLease:Enabled"] = "true",
                        ["ManagedLease:InstanceId"] = "logical-1",
                        ["ManagedLease:GenerationId"] = "generation-1",
                        ["ManagedLease:SigningKeyReference"] = $"${keyName}",
                        ["ManagedLease:MaxClockSkewSeconds"] = "0"
                    });
                },
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var denied = await client.PostAsync("/api/v1/management/resume", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.Conflict, denied.StatusCode);
                    Assert.Contains("lease_required",
                        await denied.Content.ReadAsStringAsync(cancellationToken), StringComparison.Ordinal);

                    var issued = DateTimeOffset.UtcNow;
                    var expiry = issued.AddSeconds(30);
                    var payload = $"logical-1\ngeneration-1\n1\n{issued.ToUnixTimeMilliseconds()}\n{expiry.ToUnixTimeMilliseconds()}";
                    var signature = Convert.ToBase64String(HMACSHA256.HashData(
                        Encoding.UTF8.GetBytes(key), Encoding.UTF8.GetBytes(payload)));
                    var lease = new ManagedLeaseRequest(
                        "logical-1", "generation-1", 1, issued, expiry, signature);
                    var invalid = await client.PutAsJsonAsync("/api/v1/management/lease",
                        lease with { Signature = "bad" }, cancellationToken);
                    Assert.Equal(HttpStatusCode.Forbidden, invalid.StatusCode);
                    var accepted = await client.PutAsJsonAsync(
                        "/api/v1/management/lease", lease, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, accepted.StatusCode);

                    var resumed = await client.PostAsync("/api/v1/management/resume", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, resumed.StatusCode);
                    using var status = JsonDocument.Parse(await client.GetStringAsync(
                        "/api/v1/management/status", cancellationToken));
                    Assert.Equal("managed", status.RootElement.GetProperty("dispatchMode").GetString());
                    Assert.Equal(1, status.RootElement.GetProperty("currentEpoch").GetInt64());
                    Assert.Equal(JsonValueKind.Null,
                        status.RootElement.GetProperty("dispatchDeniedReason").ValueKind);
                    await app.StopAsync(cancellationToken);
                });
            Assert.True(exitCode == 0, stderr.ToString());
        }
        finally
        {
            Environment.SetEnvironmentVariable(keyName, null);
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    [Trait("Spec", "17.4")]
    public async Task ManagementEndpoints_ShouldPauseDrainAndResumeWithStableResponses()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath], stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();

                    var invalid = await client.PostAsync(
                        "/api/v1/management/drain?timeout_ms=-1", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.BadRequest, invalid.StatusCode);
                    Assert.Contains("invalid_drain_timeout",
                        await invalid.Content.ReadAsStringAsync(cancellationToken), StringComparison.Ordinal);
                    var malformed = await client.PostAsync(
                        "/api/v1/management/drain?timeout_ms=not-a-number", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.BadRequest, malformed.StatusCode);
                    Assert.Contains("invalid_drain_timeout",
                        await malformed.Content.ReadAsStringAsync(cancellationToken), StringComparison.Ordinal);

                    var pause = await client.PostAsync("/api/v1/management/pause", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, pause.StatusCode);
                    using var paused = JsonDocument.Parse(await client.GetStringAsync(
                        "/api/v1/management/status", cancellationToken));
                    Assert.Equal("suspended", paused.RootElement.GetProperty("state").GetString());
                    Assert.True(paused.RootElement.GetProperty("quiescent").GetBoolean());
                    Assert.Equal("standalone", paused.RootElement.GetProperty("dispatchMode").GetString());
                    Assert.Equal(JsonValueKind.Null, paused.RootElement.GetProperty("dispatchDeniedReason").ValueKind);

                    await using (var scope = app.Services.CreateAsyncScope())
                    {
                        var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
                        db.Runs.Add(new RunEntity
                        {
                            Id = "drain-test-run",
                            IssueId = "drain-test-issue",
                            IssueIdentifier = "#drain",
                            OwnerInstanceId = "drain-test-owner",
                            Status = RunStatusNames.Running,
                            State = "Open",
                            StartedAtUtc = DateTimeOffset.UtcNow
                        });
                        // A running worker holds a lease even while dispatch is paused.
                        // Without it, background recovery can turn this fixture into a retry.
                        db.InstanceLeases.Add(new InstanceLeaseEntity
                        {
                            LeaseName = WorkerLeaseNames.ForAttempt("drain-test-run", "drain-test-attempt"),
                            OwnerInstanceId = "drain-test-owner",
                            AcquiredAtUtc = DateTimeOffset.UtcNow,
                            UpdatedAtUtc = DateTimeOffset.UtcNow,
                            ExpiresAtUtc = DateTimeOffset.UtcNow.AddMinutes(5)
                        });
                        await db.SaveChangesAsync(cancellationToken);
                    }

                    var draining = await client.PostAsync(
                        "/api/v1/management/drain?timeout_ms=0", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.Accepted, draining.StatusCode);
                    using (var payload = JsonDocument.Parse(await draining.Content.ReadAsStringAsync(cancellationToken)))
                    {
                        Assert.Equal("draining", payload.RootElement.GetProperty("state").GetString());
                        Assert.False(payload.RootElement.GetProperty("quiescent").GetBoolean());
                    }

                    await using (var scope = app.Services.CreateAsyncScope())
                    {
                        var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
                        var run = await db.Runs.SingleAsync(item => item.Id == "drain-test-run", cancellationToken);
                        run.Status = RunStatusNames.Succeeded;
                        db.InstanceLeases.Remove(await db.InstanceLeases.SingleAsync(
                            lease => lease.LeaseName == WorkerLeaseNames.ForAttempt("drain-test-run", "drain-test-attempt"),
                            cancellationToken));
                        await db.SaveChangesAsync(cancellationToken);
                    }

                    var drained = await client.PostAsync(
                        "/api/v1/management/drain?timeout_ms=0", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, drained.StatusCode);

                    var resume = await client.PostAsync("/api/v1/management/resume", null, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, resume.StatusCode);
                    using var resumed = JsonDocument.Parse(await resume.Content.ReadAsStringAsync(cancellationToken));
                    Assert.Equal("running", resumed.RootElement.GetProperty("state").GetString());
                    await app.StopAsync(cancellationToken);
                });
            Assert.True(exitCode == 0, stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task HealthEndpoint_ShouldReturnSuccess()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var response = await client.GetAsync("/api/v1/health", cancellationToken);
                    statusCode = response.StatusCode;
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.OK, statusCode);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task RuntimeEndpoint_ShouldReturnConfiguredDefaults()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var response = await client.GetAsync("/api/v1/runtime", cancellationToken);
                    statusCode = response.StatusCode;
                    content = await response.Content.ReadAsStringAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.OK, statusCode);
            Assert.NotNull(content);
            Assert.Contains("\"intervalMs\":600000", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"maxConcurrentAgents\":5", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"maxTurns\":20", content, StringComparison.OrdinalIgnoreCase);
            using var runtime = JsonDocument.Parse(content);
            Assert.Equal("standalone", runtime.RootElement.GetProperty("orchestration").GetProperty("dispatchMode").GetString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task StateEndpoint_ShouldReturnSnapshotShape()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    content = await client.GetStringAsync("/api/v1/state", cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.NotNull(content);
            Assert.Contains("\"counts\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"tracked\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"activity\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"coordination\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"codex_totals\"", content, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    [Trait("Spec", "17.4")]
    public async Task Dashboard_ShouldReadCommittedStateWhileLegacyFileInstallationHasAWriter()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-dashboard-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync([workflowPath], stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: RegisterFakeTracker,
                runApplicationAsync: async (app, ct) =>
                {
                    await app.StartAsync(ct);
                    using var client = app.GetTestClient();
                    var before = await client.GetFromJsonAsync<JsonElement>("/api/v1/state", ct);
                    await using var scope = app.Services.CreateAsyncScope();
                    var writer = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
                    await using var tx = await writer.Database.BeginTransactionAsync(ct);
                    await writer.Database.ExecuteSqlRawAsync("UPDATE runtime_totals SET TotalTokens = TotalTokens + 10", ct);
                    await writer.Database.ExecuteSqlRawAsync("UPDATE management_control SET Paused = 1", ct);
                    var stateRead = client.GetFromJsonAsync<JsonElement>("/api/v1/state", ct);
                    var statusRead = client.GetFromJsonAsync<JsonElement>("/api/v1/management/status", ct);
                    await Task.WhenAll(stateRead, statusRead).WaitAsync(TimeSpan.FromSeconds(5), ct);
                    Assert.Equal(before.GetProperty("codex_totals").GetProperty("total_tokens").GetInt64(),
                        (await stateRead).GetProperty("codex_totals").GetProperty("total_tokens").GetInt64());
                    Assert.False((await statusRead).GetProperty("paused").GetBoolean());
                    await tx.RollbackAsync(ct);
                    await app.StopAsync(ct);
                });
            Assert.True(exitCode == 0, stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task StateEndpoint_ShouldSuppressFallbackOnlyOtherMessageActivityEntries()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        string? content = null;

        try
        {
            await SeedIssueStateAsync(
                dbPath,
                "MT-650",
                includeFallbackOtherMessageEvent: true,
                includeMeaningfulOtherMessageEvent: true);

            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    content = await client.GetStringAsync("/api/v1/state", cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.NotNull(content);

            var responseContent = content!;
            using var document = JsonDocument.Parse(responseContent);
            var activity = document.RootElement
                .GetProperty("activity")
                .EnumerateArray()
                .Select(entry => new
                {
                    Event = entry.GetProperty("event").GetString(),
                    Message = entry.TryGetProperty("message", out var messageProperty) && messageProperty.ValueKind != JsonValueKind.Null
                        ? messageProperty.GetString()
                        : null
                })
                .ToList();

            Assert.DoesNotContain(activity, entry => entry.Event is "rate_limits_updated" or "item/agentMessage/delta");
            Assert.DoesNotContain(activity, entry => (entry.Event is "item/completed" or "turn/started") && entry.Message == entry.Event);
            Assert.Equal(47, document.RootElement.GetProperty("rate_limits").GetProperty("remaining").GetInt32());
            Assert.Equal(document.RootElement.GetProperty("running")[0].GetProperty("last_event_at").GetDateTimeOffset(),
                document.RootElement.GetProperty("rate_limits_reported_at").GetDateTimeOffset());
            Assert.DoesNotContain(activity, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.IsNullOrWhiteSpace(entry.Message));
            Assert.DoesNotContain(activity, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "other_message", StringComparison.OrdinalIgnoreCase));
            Assert.Contains(activity, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "Planner emitted a plain-text note.", StringComparison.Ordinal));
            Assert.Contains(activity, entry =>
                string.Equals(entry.Event, "notification", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "Working on tests", StringComparison.Ordinal));
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task StateEndpoint_ShouldReturnTrackedIssueDistributionIncludingClosedIssues()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        string? content = null;

        try
        {
            await SeedTrackedIssueCacheAsync(
                dbPath,
                ("issue-1", "MT-651", "Close stale worktree", "Closed"),
                ("issue-2", "MT-652", "Keep polling active items", "Open"),
                ("issue-3", "MT-653", "Archive completed lease rows", "Closed"));

            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    content = await client.GetStringAsync("/api/v1/state", cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.NotNull(content);

            using var document = JsonDocument.Parse(content!);
            var groupsByState = document.RootElement
                .GetProperty("tracked")
                .GetProperty("by_state")
                .EnumerateArray()
                .ToDictionary(
                    group => group.GetProperty("state").GetString() ?? string.Empty,
                    group => group.GetProperty("count").GetInt32(),
                    StringComparer.OrdinalIgnoreCase);

            Assert.Equal(3, document.RootElement.GetProperty("counts").GetProperty("tracked").GetInt32());
            Assert.Equal(2, groupsByState["Closed"]);
            Assert.Equal(1, groupsByState["Open"]);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task RefreshEndpoint_ShouldQueueBestEffortPoll()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var response = await client.PostAsync("/api/v1/refresh", content: null, cancellationToken);
                    statusCode = response.StatusCode;
                    content = await response.Content.ReadAsStringAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.Accepted, statusCode);
            Assert.NotNull(content);
            Assert.Contains("\"queued\":true", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"operations\"", content, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task RootEndpoint_ShouldServeDashboardHtml()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var response = await client.GetAsync("/", cancellationToken);
                    statusCode = response.StatusCode;
                    content = await response.Content.ReadAsStringAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.OK, statusCode);
            Assert.NotNull(content);
            var htmlContent = content!;
            Assert.Contains("Symphony Control Room", htmlContent, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("dashboard-shell", htmlContent, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("dashboard-rail", htmlContent, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("aria-describedby=\"brand-version\"", htmlContent);
            Assert.Contains("id=\"brand-version\"", htmlContent);
            Assert.Contains("aria-label=\"Pause Symphony\"", htmlContent);
            Assert.Contains("aria-label=\"Resume Symphony\"", htmlContent);
            Assert.Contains("id=\"dispatch-message\"", htmlContent);
            foreach (var view in new[] { "overview", "issues", "logs", "config", "instance" })
            {
                Assert.Contains($"data-nav=\"{view}\"", htmlContent);
                Assert.Contains($"data-view=\"{view}\"", htmlContent);
            }
            Assert.Contains("Skip to content", htmlContent);

        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Theory]
    [InlineData("/assets/dashboard.css", "text/css")]
    [InlineData("/assets/dashboard.js", "text/javascript")]
    [InlineData("/assets/dispatch.js", "text/javascript")]
    [InlineData("/assets/leases.js", "text/javascript")]
    [InlineData("/assets/configuration.js", "text/javascript")]
    [InlineData("/assets/codex-mcp.js", "text/javascript")]
    [InlineData("/assets/codex-models.js", "text/javascript")]
    [InlineData("/assets/logs.js", "text/javascript")]
    [InlineData("/assets/rates.js", "text/javascript")]
    [InlineData("/assets/ui.js", "text/javascript")]
    [InlineData("/assets/fonts/dm-sans.woff2", "font/woff2")]
    [InlineData("/assets/fonts/control-icons.woff2", "font/woff2")]
    public async Task DashboardServesItsLocalAssets(string asset, string mediaType)
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        using var stderr = new StringWriter();
        try
        {
            var code = await SymphonyHostApplication.RunCliAsync([workflowPath], stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: RegisterFakeTracker, runApplicationAsync: async (app, ct) =>
                {
                    await app.StartAsync(ct);
                    using var client = app.GetTestClient();
                    using var response = await client.GetAsync(asset, ct);
                    Assert.Equal(HttpStatusCode.OK, response.StatusCode);
                    Assert.Equal(mediaType, response.Content.Headers.ContentType?.MediaType);
                    Assert.NotEmpty(await response.Content.ReadAsByteArrayAsync(ct));
                    await app.StopAsync(ct);
                });
            Assert.True(code == 0, stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task WorkflowEndpoint_ShouldReturnStructuredErrorWhenWorkflowFileDisappears()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    TryDeleteFile(workflowPath);
                    using var client = app.GetTestClient();
                    var response = await client.GetAsync("/api/v1/workflow", cancellationToken);
                    statusCode = response.StatusCode;
                    content = await response.Content.ReadAsStringAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.BadRequest, statusCode);
            Assert.NotNull(content);
            Assert.Contains("\"code\":\"missing_workflow_file\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"message\"", content, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public async Task MarketplaceWorkflowEditsRequireOperatorAccessAndPreserveDeploymentPolicyAcrossRestarts()
    {
        var directory = Directory.CreateTempSubdirectory();
        var policyPath = Path.Combine(directory.FullName, "installed-WORKFLOW.md");
        var workflowPath = Path.Combine(directory.FullName, "WORKFLOW.md");
        const string seed = """
            ---
            tracker:
              kind: github
              api_key: fixture-secret
              owner: example
              repo: project
              labels: [symphony-approved]
            polling:
              interval_ms: 600000
            agent:
              max_concurrent_agents: 5
              max_turns: 20
            codex:
              thread_sandbox: workspace-write
              turn_sandbox_policy: workspace-write
            ---
            Initial instructions.
            """;
        const string origin = "https://preview.example";
        const string route = "/api/v1/workflow";
        var proof = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        using var stderr = new StringWriter();
        Task<int> RunHost(Func<WebApplication, CancellationToken, Task> run) =>
            SymphonyHostApplication.RunCliAsync([workflowPath], stderr,
                configureBuilder: builder =>
                {
                    ConfigureTestServer(builder, Path.Combine(directory.FullName, "symphony.db"));
                    builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
                    {
                        ["MarketplaceReporting:InstalledWorkflowPath"] = policyPath,
                        ["MarketplaceReporting:Origin"] = origin,
                        ["MarketplaceReporting:ProofHash"] = Convert.ToHexString(SHA256.HashData(Encoding.ASCII.GetBytes(proof))).ToLowerInvariant()
                    });
                }, configureServices: RegisterFakeTracker, runApplicationAsync: run);
        try
        {
            await File.WriteAllTextAsync(policyPath, seed);
            await File.WriteAllTextAsync(workflowPath, seed);
            var result = await RunHost(async (app, ct) =>
            {
                await app.StartAsync(ct);
                using var client = app.GetTestClient();
                Assert.Equal(HttpStatusCode.Forbidden, (await client.GetAsync(route, ct)).StatusCode);
                client.DefaultRequestHeaders.Add("X-Symphony-Options-Proof", proof);
                var get = await client.GetAsync(route, ct);
                client.DefaultRequestHeaders.Remove("X-Symphony-Options-Proof");
                Assert.Equal("scoped", get.Headers.GetValues("X-Symphony-Workflow-Access").Single());
                var initial = (await get.Content.ReadFromJsonAsync<WorkflowEditorDocument>(ct))!;
                var edit = initial with
                {
                    PromptTemplate = "Updated test instructions.",
                    FrontMatterText = initial.FrontMatterText.Replace("[symphony-approved]", "[symphony-approved, docs]")
                        .Replace("600000", "45000").Replace("agents: 5", "agents: 2").Replace("turns: 20", "turns: 3")
                        .Replace("repo: project", "repo: project\n  milestone: pilot").Replace("codex:", "codex:\n  read_timeout_ms: 12000")
                };
                client.DefaultRequestHeaders.Add("Origin", origin);
                Assert.Equal(HttpStatusCode.Forbidden, (await client.PutAsJsonAsync(route, edit, ct)).StatusCode);
                client.DefaultRequestHeaders.Add("X-Symphony-Options-Proof", proof);
                client.DefaultRequestHeaders.Remove("Origin");
                client.DefaultRequestHeaders.Add("Origin", "https://different.example");
                Assert.Equal(HttpStatusCode.Forbidden, (await client.PutAsJsonAsync(route, edit, ct)).StatusCode);
                client.DefaultRequestHeaders.Remove("Origin");
                client.DefaultRequestHeaders.Add("Origin", origin);

                foreach (var (original, invalid) in new[] {
                    ("repo: project", "repo: other"), ("workspace-write", "read-only"),
                    ("[symphony-approved, docs]", "[docs!]"), ("45000", "1000"), ("agents: 2", "agents: 6"), ("turns: 3", "turns: 0") })
                {
                    var rejected = edit with { FrontMatterText = edit.FrontMatterText.Replace(original, invalid) };
                    Assert.Equal(HttpStatusCode.BadRequest, (await client.PutAsJsonAsync(route, rejected, ct)).StatusCode);
                }
                foreach (var labels in new[] { "[docs]", "[]" })
                {
                    var workflow = edit with { FrontMatterText = edit.FrontMatterText.Replace("[symphony-approved, docs]", labels) };
                    var result = await client.PostAsJsonAsync(route + "/validate", workflow, ct);
                    Assert.True((await result.Content.ReadFromJsonAsync<WorkflowEditorValidationResult>(ct))!.Valid);
                }
                var validation = await client.PostAsJsonAsync(route + "/validate", edit, ct);
                Assert.True((await validation.Content.ReadFromJsonAsync<WorkflowEditorValidationResult>(ct))!.Valid);
                Assert.Equal(seed, await File.ReadAllTextAsync(workflowPath, ct));
                Assert.Equal(HttpStatusCode.OK, (await client.PutAsJsonAsync(route, edit, ct)).StatusCode);
                Assert.Equal(HttpStatusCode.Conflict, (await client.PutAsJsonAsync(route, initial, ct)).StatusCode);
                var current = await app.Services.GetRequiredService<IWorkflowDefinitionProvider>().GetCurrentAsync(ct);
                Assert.Equal(["symphony-approved", "docs"], current.Runtime.Tracker.Labels);
                Assert.Equal(45_000, current.Runtime.Polling.IntervalMs);
                Assert.Equal("pilot", current.Runtime.Tracker.Milestone);
                Assert.Equal(12_000, current.Runtime.Codex.ReadTimeoutMs);
                Assert.Equal(2, current.Runtime.Agent.MaxConcurrentAgents);
                Assert.Equal(3, current.Runtime.Agent.MaxTurns);
                Assert.Equal(edit.PromptTemplate, current.PromptTemplate);
                await app.StopAsync(ct);
            });
            Assert.True(result == 0, stderr.ToString());
            Assert.Equal(seed, await File.ReadAllTextAsync(policyPath));

            result = await RunHost(async (app, ct) =>
            {
                var provider = app.Services.GetRequiredService<IWorkflowDefinitionProvider>();
                var restored = await provider.GetCurrentAsync(ct);
                Assert.Equal("Updated test instructions.", restored.PromptTemplate);
                Assert.Equal(3, restored.Runtime.Agent.MaxTurns);
                var content = await File.ReadAllTextAsync(workflowPath, ct);
                await File.WriteAllTextAsync(workflowPath, content.Replace("repo: project", "repo: changed-on-disk"), ct);
                Assert.Equal(restored.ContentRevision, (await provider.GetCurrentAsync(ct)).ContentRevision);
            });
            Assert.True(result == 0, stderr.ToString());
            Assert.Equal(1, await RunHost((_, _) => Task.CompletedTask));
            Assert.Contains("marketplace_locked_fields", stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            directory.Delete(true);
        }
    }

    [Fact]
    public async Task WorkflowEndpoint_ShouldMaskInlineTrackerApiKeysAndPersistEdits()
    {
        var workflowPath = CreateWorkflowPath("""
            ---
            tracker:
              kind: github
              endpoint: https://api.github.com/graphql
              api_key: inline-secret-token
              owner: released
              repo: symphony
            polling:
              interval_ms: 600000
            agent:
              max_concurrent_agents: 5
            ---
            Prompt body.
            """);
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        WorkflowEditorDocument? workflowDocument = null;
        HttpStatusCode? saveStatusCode = null;
        string? runtimeContent = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();

                    workflowDocument = await client.GetFromJsonAsync<WorkflowEditorDocument>("/api/v1/workflow", cancellationToken);
                    Assert.NotNull(workflowDocument);
                    Assert.True(workflowDocument!.HasMaskedTrackerApiKey);
                    Assert.Contains(WorkflowEditorService.TrackerApiKeyPlaceholder, workflowDocument.FrontMatterText, StringComparison.Ordinal);

                    var updatedDocument = workflowDocument with
                    {
                        FrontMatterText = workflowDocument.FrontMatterText.Replace("owner: released", "owner: updated-owner", StringComparison.Ordinal),
                        PromptTemplate = "Updated prompt body."
                    };

                    var saveResponse = await client.PutAsJsonAsync("/api/v1/workflow", updatedDocument, cancellationToken);
                    saveStatusCode = saveResponse.StatusCode;
                    runtimeContent = await client.GetStringAsync("/api/v1/runtime", cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.OK, saveStatusCode);
            Assert.NotNull(runtimeContent);
            Assert.Contains("\"owner\":\"updated-owner\"", runtimeContent, StringComparison.OrdinalIgnoreCase);

            var persistedContent = await File.ReadAllTextAsync(workflowPath);
            Assert.Contains("api_key: inline-secret-token", persistedContent, StringComparison.Ordinal);
            Assert.DoesNotContain(WorkflowEditorService.TrackerApiKeyPlaceholder, persistedContent, StringComparison.Ordinal);
            Assert.Contains("owner: updated-owner", persistedContent, StringComparison.Ordinal);
            Assert.Contains("Updated prompt body.", persistedContent, StringComparison.Ordinal);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task WorkflowEndpoint_ShouldValidateAndReturnTypedConflictWithoutExposingSecrets()
    {
        const string secret = "private-inline-api-key";
        var workflowPath = CreateWorkflowPath("---\ntracker:\n  kind: github\n  api_key: " + secret + "\n  owner: released\n  repo: symphony\n---\nPrompt A\n");
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath], stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    var original = await client.GetFromJsonAsync<WorkflowEditorDocument>("/api/v1/workflow", cancellationToken);
                    Assert.NotNull(original);
                    Assert.False(string.IsNullOrWhiteSpace(original!.ContentRevision));
                    Assert.Equal(original.ContentRevision, original.EffectiveLoadedRevision);
                    Assert.DoesNotContain(secret, JsonSerializer.Serialize(original), StringComparison.Ordinal);

                    var invalid = original with { PromptTemplate = "{{ if }}" };
                    var validationResponse = await client.PostAsJsonAsync("/api/v1/workflow/validate", invalid, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, validationResponse.StatusCode);
                    var validationText = await validationResponse.Content.ReadAsStringAsync(cancellationToken);
                    Assert.Contains("\"valid\":false", validationText, StringComparison.OrdinalIgnoreCase);
                    Assert.DoesNotContain(secret, validationText, StringComparison.Ordinal);
                    Assert.Contains("Prompt A", await File.ReadAllTextAsync(workflowPath, cancellationToken), StringComparison.Ordinal);

                    var missingRevisionResponse = await client.PutAsJsonAsync("/api/v1/workflow",
                        original with { ContentRevision = null, ExpectedRevision = null }, cancellationToken);
                    Assert.Equal((HttpStatusCode)428, missingRevisionResponse.StatusCode);

                    var saveResponse = await client.PutAsJsonAsync("/api/v1/workflow", original with { PromptTemplate = "Prompt B" }, cancellationToken);
                    Assert.Equal(HttpStatusCode.OK, saveResponse.StatusCode);
                    var conflictResponse = await client.PutAsJsonAsync("/api/v1/workflow", original with { PromptTemplate = "Prompt C" }, cancellationToken);
                    Assert.Equal(HttpStatusCode.Conflict, conflictResponse.StatusCode);
                    var conflictText = await conflictResponse.Content.ReadAsStringAsync(cancellationToken);
                    Assert.Contains("workflow_revision_conflict", conflictText, StringComparison.Ordinal);
                    Assert.DoesNotContain(secret, conflictText, StringComparison.Ordinal);
                    await app.StopAsync(cancellationToken);
                });
            Assert.True(exitCode == 0, stderr.ToString());
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
            TryDeleteFile(workflowPath + ".edit.lock");
        }
    }

    [Fact]
    public async Task WorkflowEndpoint_ShouldRejectTrackerPlaceholderWhenNoInlineSecretCanBeRestored()
    {
        var apiKeyEnvVar = $"SYMPHONY_TEST_GITHUB_TOKEN_{Guid.NewGuid():N}";
        Environment.SetEnvironmentVariable(apiKeyEnvVar, "test-token");
        var workflowPath = CreateWorkflowPath($$"""
            ---
            tracker:
              kind: github
              endpoint: https://api.github.com/graphql
              api_key: ${{apiKeyEnvVar}}
              owner: released
              repo: symphony
            polling:
              interval_ms: 600000
            agent:
              max_concurrent_agents: 5
            codex:
              command: codex app-server
              turn_timeout_ms: 3600000
              approval_policy: never
              thread_sandbox: danger-full-access
              turn_sandbox_policy: danger-full-access
              read_timeout_ms: 5000
              stall_timeout_ms: 300000
            workspace:
              root: ./workspaces
              shared_clone_path: ./workspaces/repo
              worktrees_root: ./workspaces/worktrees
              base_branch: main
            hooks:
              timeout_ms: 60000
            ---
            Prompt body.
            """);
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        HttpStatusCode? statusCode = null;
        string? content = null;

        try
        {
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();

                    var workflowDocument = await client.GetFromJsonAsync<WorkflowEditorDocument>("/api/v1/workflow", cancellationToken);
                    Assert.NotNull(workflowDocument);

                    var updatedDocument = workflowDocument! with
                    {
                        FrontMatterText = workflowDocument.FrontMatterText.Replace(
                            $"api_key: ${apiKeyEnvVar}",
                            $"api_key: {WorkflowEditorService.TrackerApiKeyPlaceholder}",
                            StringComparison.Ordinal)
                    };

                    var response = await client.PutAsJsonAsync("/api/v1/workflow", updatedDocument, cancellationToken);
                    statusCode = response.StatusCode;
                    content = await response.Content.ReadAsStringAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.Equal(HttpStatusCode.BadRequest, statusCode);
            Assert.NotNull(content);
            Assert.Contains(WorkflowEditorService.InvalidTrackerApiKeyPlaceholderCode, content, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Environment.SetEnvironmentVariable(apiKeyEnvVar, null);
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task IssueEndpoint_ShouldReturnTrackedIssueDetails()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        string? content = null;

        try
        {
            await SeedIssueStateAsync(dbPath, "MT-649");

            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    content = await client.GetStringAsync("/api/v1/MT-649", cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.NotNull(content);
            Assert.Contains("\"issue_identifier\":\"MT-649\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"workspace\"", content, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("\"recent_events\"", content, StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task IssueEndpoint_ShouldSuppressFallbackOnlyOtherMessageRecentEvents()
    {
        var workflowPath = CreateValidWorkflowPath();
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();
        string? content = null;

        try
        {
            await SeedIssueStateAsync(
                dbPath,
                "MT-650",
                includeFallbackOtherMessageEvent: true,
                includeMeaningfulOtherMessageEvent: true);

            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder => ConfigureTestServer(builder, dbPath),
                configureServices: services => RegisterFakeTracker(services),
                runApplicationAsync: async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    using var client = app.GetTestClient();
                    content = await client.GetStringAsync("/api/v1/MT-650", cancellationToken);
                    using var quietIssue = JsonDocument.Parse(await client.GetStringAsync("/api/v1/MT-quiet", cancellationToken));
                    Assert.Empty(quietIssue.RootElement.GetProperty("recent_events").EnumerateArray());
                    await app.StopAsync(cancellationToken);
                });

            Assert.True(exitCode == 0, stderr.ToString());
            Assert.NotNull(content);

            var responseContent = content!;
            using var document = JsonDocument.Parse(responseContent);
            var recentEvents = document.RootElement
                .GetProperty("recent_events")
                .EnumerateArray()
                .Select(entry => new
                {
                    Event = entry.GetProperty("event").GetString(),
                    Message = entry.TryGetProperty("message", out var messageProperty) && messageProperty.ValueKind != JsonValueKind.Null
                        ? messageProperty.GetString()
                        : null
                })
                .ToList();

            Assert.DoesNotContain(recentEvents, entry => entry.Event is "rate_limits_updated" or "item/agentMessage/delta");
            Assert.DoesNotContain(recentEvents, entry => (entry.Event is "item/completed" or "turn/started") && entry.Message == entry.Event);
            Assert.DoesNotContain(recentEvents, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.IsNullOrWhiteSpace(entry.Message));
            Assert.DoesNotContain(recentEvents, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "other_message", StringComparison.OrdinalIgnoreCase));
            Assert.Contains(recentEvents, entry =>
                string.Equals(entry.Event, "other_message", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "Planner emitted a plain-text note.", StringComparison.Ordinal));
            Assert.Contains(recentEvents, entry =>
                string.Equals(entry.Event, "notification", StringComparison.OrdinalIgnoreCase) &&
                string.Equals(entry.Message, "Working on tests", StringComparison.Ordinal));
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    [Fact]
    public async Task HostStartup_ShouldFailFastWhenWorkflowApiKeyCannotBeResolved()
    {
        var missingApiKeyEnvVar = $"SYMPHONY_MISSING_API_KEY_{Guid.NewGuid():N}";
        var workflowPath = CreateWorkflowPath($$"""
            ---
            tracker:
              kind: github
              endpoint: https://api.github.com/graphql
              api_key: ${{missingApiKeyEnvVar}}
              owner: released
              repo: symphony
            polling:
              interval_ms: 600000
            agent:
              max_concurrent_agents: 5
            codex:
              command: codex app-server
              turn_timeout_ms: 3600000
              approval_policy: never
              thread_sandbox: danger-full-access
              turn_sandbox_policy: danger-full-access
              read_timeout_ms: 5000
              stall_timeout_ms: 300000
            workspace:
              root: ./workspaces
              shared_clone_path: ./workspaces/repo
              worktrees_root: ./workspaces/worktrees
              base_branch: main
            hooks:
              timeout_ms: 60000
            ---
            Prompt body.
            """);
        var dbPath = Path.Combine(Path.GetTempPath(), $"symphony-int-{Guid.NewGuid():N}.db");
        var stderr = new StringWriter();

        try
        {
            Environment.SetEnvironmentVariable(missingApiKeyEnvVar, null);
            var exitCode = await SymphonyHostApplication.RunCliAsync(
                [workflowPath],
                stderr,
                configureBuilder: builder =>
                {
                    builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
                    {
                        ["Persistence:ConnectionString"] = $"Data Source={dbPath};Cache=Shared;Mode=ReadWriteCreate"
                    });
                },
                runApplicationAsync: static async (app, cancellationToken) =>
                {
                    await app.StartAsync(cancellationToken);
                    await app.StopAsync(cancellationToken);
                });

            Assert.Equal(1, exitCode);
            Assert.Contains("missing_tracker_api_key", stderr.ToString(), StringComparison.OrdinalIgnoreCase);
            Assert.Contains("tracker.api_key", stderr.ToString(), StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            TryDeleteFile(dbPath);
            TryDeleteFile(workflowPath);
        }
    }

    private static string CreateValidWorkflowPath()
    {
        return CreateWorkflowPath("""
            ---
            tracker:
              kind: github
              endpoint: https://api.github.com/graphql
              api_key: test-token
              owner: released
              repo: symphony
            polling:
              interval_ms: 600000
            agent:
              max_concurrent_agents: 5
            codex:
              command: codex app-server
              turn_timeout_ms: 3600000
              approval_policy: never
              thread_sandbox: danger-full-access
              turn_sandbox_policy: danger-full-access
              read_timeout_ms: 5000
              stall_timeout_ms: 300000
            workspace:
              root: ./workspaces
              shared_clone_path: ./workspaces/repo
              worktrees_root: ./workspaces/worktrees
              base_branch: main
            hooks:
              timeout_ms: 60000
            ---
            Prompt body.
            """);
    }

    private static string CreateWorkflowPath(string content)
    {
        var workflowPath = Path.Combine(Path.GetTempPath(), $"symphony-int-workflow-{Guid.NewGuid():N}.md");
        File.WriteAllText(workflowPath, content);
        return workflowPath;
    }

    private static void ConfigureTestServer(WebApplicationBuilder builder, string dbPath)
    {
        builder.WebHost.UseTestServer();
        builder.Services.AddSingleton<Microsoft.AspNetCore.Hosting.IStartupFilter, LoopbackTestConnection>();
        builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["Persistence:ConnectionString"] = $"Data Source={dbPath};Cache=Shared;Mode=ReadWriteCreate"
        });
    }

    private sealed class LoopbackTestConnection : Microsoft.AspNetCore.Hosting.IStartupFilter
    {
        public Action<IApplicationBuilder> Configure(Action<IApplicationBuilder> next) => app =>
        {
            app.Use((context, nextMiddleware) =>
            {
                context.Connection.RemoteIpAddress = IPAddress.Loopback;
                return nextMiddleware(context);
            });
            next(app);
        };
    }

    private static void RegisterFakeTracker(IServiceCollection services)
    {
        var trackerClient = new FakeGitHubTrackerClient();
        services.AddSingleton<ITrackerClient>(trackerClient);
        services.AddSingleton<IGitHubTrackerClient>(trackerClient);
    }

    private static async Task SeedIssueStateAsync(
        string dbPath,
        string issueIdentifier,
        bool includeFallbackOtherMessageEvent = false,
        bool includeMeaningfulOtherMessageEvent = false)
    {
        var options = new DbContextOptionsBuilder<SymphonyDbContext>()
            .UseSqlite($"Data Source={dbPath};Cache=Shared;Mode=ReadWriteCreate")
            .Options;

        await using var dbContext = new SymphonyDbContext(options);
        await dbContext.Database.MigrateAsync();
        var now = DateTimeOffset.UtcNow;

        dbContext.Runs.Add(new RunEntity
        {
            Id = "run-1",
            IssueId = "issue-1",
            IssueIdentifier = issueIdentifier,
            OwnerInstanceId = "instance-1",
            Status = RunStatusNames.Running,
            State = "Open",
            SessionId = "thread-1-turn-1",
            LastEvent = "notification",
            LastMessage = "Working on tests",
            StartedAtUtc = now.AddMinutes(-1),
            LastEventAtUtc = now,
            TurnCount = 2,
            InputTokens = 10,
            OutputTokens = 5,
            TotalTokens = 15
        });
        dbContext.RunAttempts.Add(new RunAttemptEntity
        {
            Id = "attempt-1",
            RunId = "run-1",
            IssueId = "issue-1",
            Status = RunStatusNames.Running,
            StartedAtUtc = now.AddMinutes(-1)
        });
        dbContext.WorkspaceRecords.Add(new WorkspaceRecordEntity
        {
            IssueId = "issue-1",
            IssueIdentifier = issueIdentifier,
            WorkspacePath = @"C:\tmp\MT-649",
            BranchName = "feature/mt-649",
            LastPreparedAtUtc = now.AddMinutes(-2)
        });
        dbContext.EventLog.Add(new EventLogEntity
        {
            IssueId = "issue-1",
            IssueIdentifier = issueIdentifier,
            RunId = "run-1",
            RunAttemptId = "attempt-1",
            SessionId = "thread-1-turn-1",
            EventName = "notification",
            Level = "Information",
            Message = "Working on tests",
            OccurredAtUtc = now
        });

        if (includeFallbackOtherMessageEvent)
        {
            dbContext.EventLog.Add(new EventLogEntity { IssueIdentifier = "MT-quiet",
                EventName = "thread/status/changed", OccurredAtUtc = now });
            dbContext.EventLog.Add(new EventLogEntity { IssueIdentifier = issueIdentifier, EventName = "rate_limits_updated",
                DataJson = """{"remaining":47}""", OccurredAtUtc = now });
            foreach (var name in new[] { "item/completed", "turn/started" })
                dbContext.EventLog.Add(new EventLogEntity { IssueIdentifier = issueIdentifier,
                    EventName = name, Message = name, OccurredAtUtc = now });
            for (var i = 0; i < 50; i++)
                dbContext.EventLog.Add(new EventLogEntity { IssueIdentifier = issueIdentifier,
                    EventName = "item/agentMessage/delta", OccurredAtUtc = now });
            dbContext.EventLog.Add(new EventLogEntity
            {
                IssueId = "issue-1",
                IssueIdentifier = issueIdentifier,
                RunId = "run-1",
                RunAttemptId = "attempt-1",
                SessionId = "thread-1-turn-1",
                EventName = "other_message",
                Level = "Information",
                Message = "other_message",
                OccurredAtUtc = now.AddSeconds(1)
            });
        }

        if (includeMeaningfulOtherMessageEvent)
        {
            dbContext.EventLog.Add(new EventLogEntity
            {
                IssueId = "issue-1",
                IssueIdentifier = issueIdentifier,
                RunId = "run-1",
                RunAttemptId = "attempt-1",
                SessionId = "thread-1-turn-1",
                EventName = "other_message",
                Level = "Information",
                Message = "Planner emitted a plain-text note.",
                OccurredAtUtc = now.AddSeconds(2)
            });
        }

        dbContext.IssueCache.Add(new IssueCacheEntity
        {
            IssueId = "issue-1",
            Identifier = issueIdentifier,
            Title = "Add runtime dashboard",
            State = "Open",
            Url = "https://github.com/released/symphony/issues/649",
            Milestone = "Sprint 12",
            LabelsJson = "[\"dashboard\",\"ui\"]",
            PullRequestsJson = "[]",
            BlockedByJson = "[]",
            CachedAtUtc = now,
            UpdatedAtUtc = now
        });
        dbContext.InstanceLeases.Add(new InstanceLeaseEntity
        {
            LeaseName = "poll-dispatch",
            OwnerInstanceId = "instance-1",
            AcquiredAtUtc = now.AddMinutes(-1),
            UpdatedAtUtc = now,
            ExpiresAtUtc = now.AddMinutes(10)
        });

        await dbContext.SaveChangesAsync();
    }

    private static async Task SeedTrackedIssueCacheAsync(
        string dbPath,
        params (string IssueId, string IssueIdentifier, string Title, string State)[] issues)
    {
        var options = new DbContextOptionsBuilder<SymphonyDbContext>()
            .UseSqlite($"Data Source={dbPath};Cache=Shared;Mode=ReadWriteCreate")
            .Options;

        await using var dbContext = new SymphonyDbContext(options);
        await dbContext.Database.MigrateAsync();
        var now = DateTimeOffset.UtcNow;

        foreach (var issue in issues)
        {
            dbContext.IssueCache.Add(new IssueCacheEntity
            {
                IssueId = issue.IssueId,
                Identifier = issue.IssueIdentifier,
                Title = issue.Title,
                State = issue.State,
                LabelsJson = "[]",
                PullRequestsJson = "[]",
                BlockedByJson = "[]",
                CachedAtUtc = now,
                UpdatedAtUtc = now
            });
        }

        await dbContext.SaveChangesAsync();
    }

    private sealed class FakeGitHubTrackerClient : IGitHubTrackerClient
    {
        public Task<IReadOnlyList<NormalizedIssue>> FetchCandidateIssuesAsync(
            TrackerQuery query,
            CancellationToken cancellationToken = default)
        {
            return Task.FromResult<IReadOnlyList<NormalizedIssue>>([]);
        }

        public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByStatesAsync(
            TrackerQuery query,
            IReadOnlyList<string> states,
            CancellationToken cancellationToken = default)
        {
            return Task.FromResult<IReadOnlyList<NormalizedIssue>>([]);
        }

        public Task<IReadOnlyList<IssueStateSnapshot>> FetchIssueStatesByIdsAsync(
            TrackerQuery query,
            IReadOnlyList<string> issueIds,
            CancellationToken cancellationToken = default)
        {
            return Task.FromResult<IReadOnlyList<IssueStateSnapshot>>([]);
        }

        public Task<GitHubGraphQlExecutionResult> ExecuteGitHubGraphQlAsync(
            TrackerQuery query,
            string graphQlDocument,
            string? variablesJson,
            CancellationToken cancellationToken = default)
        {
            return Task.FromResult(new GitHubGraphQlExecutionResult(true, "{\"data\":{}}"));
        }
    }

    private static void TryDeleteFile(string path)
    {
        for (var attempt = 0; attempt < 5; attempt++)
        {
            try
            {
                if (File.Exists(path))
                {
                    File.Delete(path);
                }

                return;
            }
            catch (IOException) when (attempt < 4)
            {
                Thread.Sleep(100);
            }
            catch (UnauthorizedAccessException) when (attempt < 4)
            {
                Thread.Sleep(100);
            }
        }
    }
}
