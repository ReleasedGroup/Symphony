using System.ComponentModel;
using System.Diagnostics;
using Symphony.Infrastructure.Processes;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner
{
    // Discovery uses the service account's Codex configuration without starting a worker thread or model turn.
    public static async Task<IReadOnlyList<CodexModelOption>> ListModelsAsync(CancellationToken ct)
    {
        const int timeoutMs = 15_000;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(timeoutMs);
        var startInfo = BuildProcessStartInfo("codex app-server", AppContext.BaseDirectory);
        foreach (var key in new[] { "GITHUB_TOKEN", "GH_TOKEN", "MARKETPLACE_LEASE_KEY", "GIT_ASKPASS" })
            startInfo.Environment.Remove(key);
        try
        {
            using var process = Process.Start(startInfo) ?? throw new IOException("Could not start Codex.");
            await using var lifetime = new OwnedProcessLifetime(process);
            process.BeginErrorReadLine(); // Drain diagnostics separately from the JSON protocol on stdout.
            var reader = new ProtocolReader(process.StandardOutput, new BoundedOutputBuffer(MaxCapturedOutputChars, "stdout"), process.Id, null);
            await InitializeAppServerAsync(process.StandardInput, reader, new { }, null, timeoutMs, deadline.Token);
            var pages = await ReadModelCatalogAsync(process.StandardInput, reader, null, timeoutMs, deadline.Token, includeHidden: false);
            return pages?.SelectMany(page => page.Models).Where(model => !model.IsHidden)
                .OrderByDescending(model => model.IsDefault).DistinctBy(model => model.Model).ToArray() ?? [];
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new IOException("Codex timed out while loading its model catalog.");
        }
        catch (Exception ex) when (ex is RunnerFailureException or Win32Exception or IOException or InvalidOperationException)
        {
            throw new IOException("Could not load models from the installed Codex CLI. Check its configuration and try again.");
        }
    }
}
