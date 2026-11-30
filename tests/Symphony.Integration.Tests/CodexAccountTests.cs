using System.Diagnostics;
using System.Text.Json;
using Microsoft.AspNetCore.Http;
using Symphony.Host.Services;
using Symphony.Infrastructure.Agent.Codex;
using Tomlyn;
using Tomlyn.Model;

namespace Symphony.Integration.Tests;

[Trait("Spec", "17.5")]
public sealed class CodexAccountTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory().FullName;
    private CodexAccountProfile Profiles => new(root);

    [Fact]
    public async Task VerifiedEnrollmentSelectsOnlyTheSubscriptionAndRestoresThePreviousProviderOnDisconnect()
    {
        string previousAuth = Path.Combine(root, "auth.json"), source = Path.Combine(root, "config.toml");
        File.WriteAllText(previousAuth, "original service account fixture");
        File.WriteAllText(source, "model_provider = 'marketplace_openai'\nmodel = 'fixture'\n[mcp_servers.docs]\nurl = 'https://example.org/mcp'\n");
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var service = Service(async (home, ready, ct) =>
        {
            ready(new("https://auth.openai.com/codex/device", "TEST-CODE"));
            await release.Task.WaitAsync(ct);
            await File.WriteAllTextAsync(Path.Combine(home, "auth.json"), "fixture-only", ct);
            return new("operator@example.org", "plus");
        });
        Guid id = Guid.NewGuid();
        Assert.Equal(200, Status(await service.StartAsync(id, default)));
        Assert.DoesNotContain("TEST-CODE", Body(service.Status()));
        Assert.Null(Profiles.Selected());
        Assert.Equal(409, Status(await service.StartAsync(Guid.NewGuid(), default)));
        Assert.Equal(409, Status(await service.CancelAsync(Guid.NewGuid(), default)));
        Assert.Equal(200, Status(await service.StartAsync(id, default)));
        release.SetResult();
        await Until(() => Body(service.Status()).Contains("connected"));
        var account = Assert.IsType<CodexAccountProfile.Connection>(Profiles.Selected());
        var start = new ProcessStartInfo();
        start.Environment["OPENAI_API_KEY"] = "unrelated-fixture";
        Profiles.ConfigureWorker(start);
        Assert.False(start.Environment.ContainsKey("OPENAI_API_KEY"));
        Assert.Equal(Profiles.Home(account.Id), start.Environment["CODEX_HOME"]);
        var settings = TomlSerializer.Deserialize<TomlTable>(File.ReadAllText(Path.Combine(Profiles.Home(account.Id), "config.toml")))!;
        Assert.Equal("openai", settings["model_provider"]);
        Assert.Equal("chatgpt", settings["forced_login_method"]);
        Assert.Equal("fixture", settings["model"]);
        Assert.True(settings.ContainsKey("mcp_servers"));
        Assert.Contains("marketplace_openai", File.ReadAllText(source));
        var restarted = Service((_, _, _) => throw new NotSupportedException());
        Assert.Contains("operator@example.org", Body(restarted.Status()));
        Assert.Equal(409, Status(await restarted.DisconnectAsync(Guid.NewGuid(), default)));
        Assert.Equal(200, Status(await restarted.DisconnectAsync(account.Id, default)));
        Assert.Null(Profiles.Selected());
        Assert.False(Profiles.HasCredential(account.Id));
        Assert.Equal("original service account fixture", File.ReadAllText(previousAuth));
    }

    [Fact]
    public async Task CancellationAndFailureDiscardTheUnverifiedCredential()
    {
        var service = Service(async (home, ready, ct) =>
        {
            await File.WriteAllTextAsync(Path.Combine(home, "auth.json"), "incomplete", ct);
            ready(new("https://auth.openai.com/codex/device", "TEST-CODE"));
            await Task.Delay(Timeout.InfiniteTimeSpan, ct);
            throw new InvalidOperationException();
        });
        Guid id = Guid.NewGuid();
        await service.StartAsync(id, default);
        Assert.Equal(200, Status(await service.CancelAsync(id, default)));
        Assert.Null(Profiles.Selected());
        Assert.Empty(Directory.GetFiles(root, "auth.json", SearchOption.AllDirectories));
        service = Service((_, _, _) => throw new IOException("provider diagnostic containing a private value"));
        var result = await service.StartAsync(Guid.NewGuid(), default);
        Assert.Equal(409, Status(result));
        Assert.DoesNotContain("private value", Body(result));
    }

    [Fact]
    public void InterruptedEnrollmentIsRecoveredAndSelectedCredentialsNeverImplicitlyFallBack()
    {
        var profiles = Profiles;
        using var writer = profiles.Acquire();
        var abandoned = profiles.Begin();
        File.WriteAllText(Path.Combine(profiles.Home(abandoned), "auth.json"), "unfinished");
        var next = profiles.Begin();
        Assert.False(Directory.Exists(profiles.Home(abandoned)));
        File.WriteAllText(Path.Combine(profiles.Home(next), "auth.json"), "verified fixture");
        profiles.Select(new(next, null, "plus"));
        profiles.Finish(next);
        File.Delete(Path.Combine(profiles.Home(next), "auth.json"));
        Assert.NotNull(Profiles.Selected());
        Assert.Throws<IOException>(() => Profiles.ConfigureWorker(new()));
    }

    private CodexAccountService Service(Func<string, Action<CodexAgentRunner.DeviceCode>, CancellationToken, Task<CodexAgentRunner.ChatGptIdentity>> login) =>
        new(Profiles, CancellationToken.None, new RefreshSignalService(TimeProvider.System), true, login, (home, _) =>
        {
            File.Delete(Path.Combine(home, "auth.json"));
            return Task.CompletedTask;
        });

    private static int? Status(IResult result) => ((IStatusCodeHttpResult)result).StatusCode;
    private static string Body(IResult result) => JsonSerializer.Serialize(((IValueHttpResult)result).Value);
    private static async Task Until(Func<bool> condition)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        while (!condition()) await Task.Delay(10, deadline.Token);
    }

    public void Dispose() => Directory.Delete(root, recursive: true);
}
