using System.ComponentModel;
using System.Diagnostics;
using System.Text.Json;

namespace Symphony.Host.Services;

internal static class CodexCloudTasks
{
    internal sealed record Submission(string? RequestKey, string? Prompt);

    internal static void Map(RouteGroupBuilder configs)
    {
        var routes = configs.MapGroup("/cloud/{target}/tasks");
        routes.MapGet("", (string target, IConfiguration configuration, CancellationToken ct) =>
            Run(configuration, target, null, ct));
        routes.MapPost("", (string target, Submission submission, IConfiguration configuration, CancellationToken ct) =>
            Run(configuration, target, submission, ct));
    }

    private static async Task<IResult> Run(IConfiguration configuration, string target, Submission? submission, CancellationToken ct)
    {
        string? catalog = configuration["MarketplaceReporting:ToolCatalogPath"];
        if (configuration["MarketplaceReporting:ProofHash"] is null || catalog is null)
            return Results.NotFound();
        if (submission is not null && (string.IsNullOrWhiteSpace(submission.Prompt) || System.Text.Encoding.UTF8.GetByteCount(submission.Prompt) > 16384))
            return Error(400, "Enter a task of up to 16 KiB.");
        object request = submission is null ? new { action = "list", target }
            : new { action = "submit", target, requestKey = submission.RequestKey, prompt = submission.Prompt };
        var start = new ProcessStartInfo("/usr/bin/python3")
        {
            WorkingDirectory = AppContext.BaseDirectory, UseShellExecute = false, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true
        };
        foreach (var arg in new[] { "-I", "-B", "/opt/symphony/cloud_tasks.py" }) start.ArgumentList.Add(arg);
        start.Environment.Clear();
        foreach (var key in new[] { "HOME", "PATH", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
                     "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy" })
            if (Environment.GetEnvironmentVariable(key) is { } value) start.Environment[key] = value;
        start.Environment["SYMPHONY_TOOL_CATALOG"] = catalog;
        if (Environment.GetEnvironmentVariable("CODEX_HOME") is { Length: > 0 } instance)
            start.Environment["SYMPHONY_INSTANCE_CODEX_HOME"] = instance;

        using var process = new Process { StartInfo = start };
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(65));
        var started = false;
        try
        {
            started = process.Start();
            var output = process.StandardOutput.ReadToEndAsync(deadline.Token);
            var diagnostics = process.StandardError.ReadToEndAsync(deadline.Token);
            await process.StandardInput.WriteAsync(JsonSerializer.Serialize(request).AsMemory(), deadline.Token);
            process.StandardInput.Close();
            await process.WaitForExitAsync(deadline.Token);
            await diagnostics;
            using var response = JsonDocument.Parse(await output);
            if (process.ExitCode == 0 && response.RootElement.TryGetProperty("result", out var result))
                return Results.Ok(result.Clone());
            var message = response.RootElement.TryGetProperty("error", out var error) ? error.GetString() : null;
            return Error(400, message is { Length: > 0 and < 300 } ? message : "The Codex Cloud request failed.");
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { return Error(504, "Codex Cloud timed out. Refresh recent tasks before submitting again."); }
        catch (Exception ex) when (ex is Win32Exception or IOException or JsonException)
        { return Error(503, "The Codex Cloud connection is unavailable."); }
        finally
        {
            if (started && !process.HasExited) process.Kill(entireProcessTree: true);
        }
    }

    private static IResult Error(int status, string message) => Results.Json(new { error = new { message } }, statusCode: status);
}
