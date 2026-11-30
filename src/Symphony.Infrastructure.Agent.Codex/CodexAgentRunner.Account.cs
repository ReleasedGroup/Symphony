using System.Diagnostics;
using System.Text.Json;
using System.Text.RegularExpressions;
using Symphony.Core.Metadata;
using Symphony.Infrastructure.Processes;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner
{
    public sealed record DeviceCode(string VerificationUrl, string UserCode);
    public sealed record ChatGptIdentity(string? Email, string Plan);

    public static Task<ChatGptIdentity> LoginWithDeviceAsync(string home, Action<DeviceCode> showCode, CancellationToken ct) =>
        WithAccountServerAsync(home, async (process, token) =>
        {
            var login = await AccountRequestAsync(process, 2, "account/login/start", new { type = "chatgptDeviceCode" }, token);
            string? id = GetString(login, "loginId"), url = GetString(login, "verificationUrl"), code = GetString(login, "userCode");
            if (GetString(login, "type") != "chatgptDeviceCode" || !Guid.TryParse(id, out _) ||
                url != "https://auth.openai.com/codex/device" || code is null ||
                !Regex.IsMatch(code, @"\A[A-Za-z0-9][A-Za-z0-9-]{3,31}\z"))
                throw new InvalidDataException("Codex returned an invalid device authorization.");
            showCode(new DeviceCode(url, code));
            try
            {
                while (true)
                {
                    using var message = await ReadAccountMessageAsync(process, token);
                    var root = message.RootElement;
                    if (GetString(root, "method") != "account/login/completed" ||
                        !root.TryGetProperty("params", out var completion) || GetString(completion, "loginId") != id) continue;
                    if (!completion.TryGetProperty("success", out var ok) || ok.ValueKind != JsonValueKind.True)
                        throw new IOException("ChatGPT sign-in was declined or expired.");
                    break;
                }
            }
            catch (OperationCanceledException)
            {
                using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(2));
                try { await AccountRequestAsync(process, 4, "account/login/cancel", new { loginId = id }, stop.Token); }
                catch (Exception ex) when (ex is IOException or OperationCanceledException or JsonException) { }
                throw;
            }
            var result = await AccountRequestAsync(process, 3, "account/read", new { refreshToken = false }, token);
            if (!result.TryGetProperty("account", out var account) || GetString(account, "type") != "chatgpt")
                throw new IOException("Codex could not verify the signed-in ChatGPT account.");
            return new ChatGptIdentity(GetString(account, "email"), GetString(account, "planType") ?? "unknown");
        }, ct);

    public static Task LogoutAccountAsync(string home, CancellationToken ct) =>
        WithAccountServerAsync(home, (process, token) => AccountRequestAsync(process, 2, "account/logout", null, token), ct);

    private static async Task<T> WithAccountServerAsync<T>(string home, Func<Process, CancellationToken, Task<T>> operation, CancellationToken ct)
    {
        // This operator session handles account RPC only and never starts a model turn.
        var info = BuildProcessStartInfo("codex app-server -c model_provider=openai -c forced_login_method=chatgpt -c cli_auth_credentials_store=file",
            AppContext.BaseDirectory, configureWorker: false);
        CodexAccountProfile.SetChatGptEnvironment(info, home);
        foreach (var key in new[] { "GITHUB_TOKEN", "GH_TOKEN", "MARKETPLACE_LEASE_KEY", "GIT_ASKPASS" })
            info.Environment.Remove(key);
        using var process = Process.Start(info) ?? throw new IOException("Could not start Codex.");
        await using var lifetime = new OwnedProcessLifetime(process);
        process.BeginErrorReadLine();
        await AccountRequestAsync(process, 1, "initialize",
            new { clientInfo = new { name = ClientName, version = SymphonyProductInfo.ProtocolVersion }, capabilities = new { } }, ct);
        await SendNotificationAsync(process.StandardInput, "initialized", new { }, ct);
        return await operation(process, ct);
    }

    private static async Task<JsonElement> AccountRequestAsync(Process process, int id, string method, object? parameters, CancellationToken ct)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(20));
        await SendRequestAsync(process.StandardInput, id, method, parameters!, deadline.Token);
        while (true)
        {
            using var message = await ReadAccountMessageAsync(process, deadline.Token);
            var root = message.RootElement;
            if (!root.TryGetProperty("id", out var received) || received.ValueKind != JsonValueKind.Number ||
                !received.TryGetInt32(out var number) || number != id) continue;
            if (root.TryGetProperty("error", out _) || !root.TryGetProperty("result", out var result))
                throw new IOException("Codex could not complete the account operation.");
            return result.Clone();
        }
    }

    private static async Task<JsonDocument> ReadAccountMessageAsync(Process process, CancellationToken ct)
    {
        var line = await process.StandardOutput.ReadLineAsync(ct) ?? throw new EndOfStreamException();
        var message = JsonDocument.Parse(line);
        if (message.RootElement.ValueKind == JsonValueKind.Object) return message;
        message.Dispose();
        throw new InvalidDataException("Invalid Codex account response.");
    }

    private static string? GetString(JsonElement element, string name) =>
        element.ValueKind == JsonValueKind.Object && element.TryGetProperty(name, out var value) &&
        value.ValueKind == JsonValueKind.String ? value.GetString() : null;
}
