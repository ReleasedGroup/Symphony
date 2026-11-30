using Symphony.Infrastructure.Agent.Codex;

namespace Symphony.Host.Services;

internal sealed class CodexAccountService
{
    internal sealed record LoginRequest(Guid Id);
    private sealed class Attempt(Guid id, CancellationTokenSource stop)
    {
        public Guid Id { get; } = id;
        public CancellationTokenSource Stop { get; } = stop;
        public string State { get; set; } = "starting";
        public DateTimeOffset? ExpiresAt { get; set; }
        public CodexAgentRunner.DeviceCode? Code { get; set; }
        public TaskCompletionSource Ready { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public Task Work { get; set; } = Task.CompletedTask;
        public bool Pending => State is "starting" or "pending";
    }

    private readonly Lock gate = new();
    private readonly CodexAccountProfile profiles;
    private readonly CancellationToken shutdown;
    private readonly RefreshSignalService refresh;
    private readonly bool marketplace;
    private readonly Func<string, Action<CodexAgentRunner.DeviceCode>, CancellationToken, Task<CodexAgentRunner.ChatGptIdentity>> login;
    private readonly Func<string, CancellationToken, Task> logout;
    private Attempt? current;

    public CodexAccountService(IHostApplicationLifetime lifetime, IConfiguration configuration, RefreshSignalService refresh)
        : this(CodexAccountProfile.ForService(), lifetime.ApplicationStopping, refresh,
            configuration["MarketplaceReporting:ProofHash"] is not null, CodexAgentRunner.LoginWithDeviceAsync, CodexAgentRunner.LogoutAccountAsync) { }

    internal CodexAccountService(CodexAccountProfile profiles, CancellationToken shutdown, RefreshSignalService refresh, bool marketplace,
        Func<string, Action<CodexAgentRunner.DeviceCode>, CancellationToken, Task<CodexAgentRunner.ChatGptIdentity>> login,
        Func<string, CancellationToken, Task> logout)
    {
        this.profiles = profiles;
        this.shutdown = shutdown;
        this.refresh = refresh;
        this.marketplace = marketplace;
        this.login = login;
        this.logout = logout;
    }

    internal static void Map(RouteGroupBuilder configs)
    {
        var account = configs.MapGroup("/codex/account");
        account.AddEndpointFilter(async (context, next) =>
        {
            try { return await next(context); }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            { return Error(503, "Codex account storage is busy or unavailable. Try again."); }
        });
        account.MapGet("", (CodexAccountService service) => service.Status());
        account.MapPost("/login", (LoginRequest request, CodexAccountService service, CancellationToken ct) => service.StartAsync(request.Id, ct));
        account.MapPost("/cancel", (LoginRequest request, CodexAccountService service, CancellationToken ct) => service.CancelAsync(request.Id, ct));
        account.MapPost("/disconnect", (LoginRequest request, CodexAccountService service, CancellationToken ct) => service.DisconnectAsync(request.Id, ct));
    }

    internal IResult Status()
    {
        lock (gate)
        {
            var account = profiles.Selected();
            bool apiKey = !string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("OPENAI_API_KEY"));
            return Results.Ok(new { source = account is not null ? "chatgpt" : marketplace ? apiKey ? "apiKey" : "unconfigured" : "configured",
                account, credentialPresent = account is not null && profiles.HasCredential(account.Id), apiKey, marketplace,
                loginState = current?.State ?? "idle", expiresAt = current?.ExpiresAt });
        }
    }

    internal async Task<IResult> StartAsync(Guid id, CancellationToken ct)
    {
        if (id == Guid.Empty) return Error(400, "A sign-in request ID is required.");
        Attempt attempt;
        lock (gate)
        {
            if (profiles.Selected() is not null) return Error(409, "Disconnect the current ChatGPT account before connecting another.");
            if (current?.Id == id) attempt = current;
            else
            {
                if (current?.Pending == true) return Error(409, "A sign-in is already in progress in another tab.");
                var writer = profiles.Acquire();
                if (profiles.Selected() is not null)
                {
                    writer.Dispose();
                    return Error(409, "A ChatGPT account is already connected.");
                }
                var stop = CancellationTokenSource.CreateLinkedTokenSource(shutdown);
                stop.CancelAfter(TimeSpan.FromMinutes(16));
                current = attempt = new Attempt(id, stop);
                attempt.Work = Task.Run(() => RunAsync(attempt, writer));
            }
        }
        await attempt.Ready.Task.WaitAsync(ct);
        lock (gate)
        {
            if (attempt.State == "connected") return Results.Ok(new { connected = true });
            return attempt.Code is { } code ? Results.Ok(new { code.VerificationUrl, code.UserCode, attempt.ExpiresAt }) :
                Error(409, attempt.State == "failed" ? "Codex could not start or verify device sign-in. Check connectivity to OpenAI and try again." :
                    "This sign-in has ended. Refresh the account status.");
        }
    }

    private async Task RunAsync(Attempt attempt, FileStream writer)
    {
        using (writer)
        using (attempt.Stop)
        {
            Guid? profile = null;
            var outcome = "failed";
            try
            {
                profile = profiles.Begin();
                var identity = await login(profiles.Home(profile.Value), code =>
                {
                    lock (gate)
                    {
                        attempt.Stop.Token.ThrowIfCancellationRequested();
                        attempt.State = "pending";
                        attempt.Code = code;
                        attempt.ExpiresAt = DateTimeOffset.UtcNow.AddMinutes(15);
                        attempt.Stop.CancelAfter(TimeSpan.FromMinutes(15));
                        attempt.Ready.TrySetResult();
                    }
                }, attempt.Stop.Token);
                lock (gate)
                {
                    attempt.Stop.Token.ThrowIfCancellationRequested();
                    profiles.Select(new(profile.Value, identity.Email, identity.Plan));
                    outcome = "connected";
                    refresh.RequestRefresh();
                }
            }
            catch (Exception) when (attempt.Stop.IsCancellationRequested)
            { outcome = attempt.ExpiresAt <= DateTimeOffset.UtcNow ? "expired" : "cancelled"; }
            catch (Exception) { outcome = attempt.ExpiresAt <= DateTimeOffset.UtcNow ? "expired" : "failed"; }
            finally
            {
                try { if (profile.HasValue) profiles.Finish(profile.Value); }
                finally
                {
                    lock (gate)
                    {
                        attempt.Code = null;
                        attempt.ExpiresAt = null;
                        attempt.State = outcome;
                        attempt.Ready.TrySetResult();
                    }
                }
            }
        }
    }

    internal async Task<IResult> CancelAsync(Guid id, CancellationToken ct)
    {
        Task work;
        lock (gate)
        {
            if (current is not { } attempt || attempt.Id != id)
                return Error(409, "This sign-in belongs to another tab or has ended.");
            if (attempt.Pending) attempt.Stop.Cancel();
            work = attempt.Work;
        }
        await work.WaitAsync(ct);
        return Status();
    }

    internal async Task<IResult> DisconnectAsync(Guid id, CancellationToken ct)
    {
        using var writer = profiles.Acquire();
        var selected = profiles.Selected();
        if (selected is null || selected.Id != id) return Error(409, "The connected account changed. Refresh before disconnecting.");
        if (profiles.HasCredential(id))
        {
            try
            {
                await logout(profiles.Home(id), ct);
                if (profiles.HasCredential(id)) throw new IOException();
            }
            catch (Exception) when (!ct.IsCancellationRequested)
            { return Error(503, "Codex could not sign out. The account is still selected. Try again."); }
        }
        lock (gate)
        {
            profiles.Disconnect();
            current = null;
        }
        refresh.RequestRefresh();
        return Status();
    }

    private static IResult Error(int status, string message) => Results.Json(new { error = new { message } }, statusCode: status);
}
