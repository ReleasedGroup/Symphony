using System.Diagnostics;
using System.Text;

using Microsoft.Data.Sqlite;
using Symphony.Infrastructure.Agent.Codex;
using Symphony.Infrastructure.Workflows;

namespace Symphony.Host.Services;

internal sealed class InstanceConfigFiles(IHostEnvironment host, IConfiguration configuration)
{
    private const int MaxBytes = 256 * 1024;
    internal sealed record Edit(string? Text, string? ExpectedRevision);
    internal sealed record ModelEdit(string? Text, CodexModelDraft.Selection? Selection);
    internal sealed record Document(string Name, string Text, string Revision, bool HasMaskedValues, bool Managed, string? ValidationError = null);
    private sealed record Target(string Path, bool Toml = false, bool Catalog = false);
    private bool Managed => configuration["MarketplaceReporting:ProofHash"] is not null;

    private Target? Resolve(string kind)
    {
        var codexHome = Environment.GetEnvironmentVariable("CODEX_HOME");
        return kind switch
        {
            "host" => new(Environment.GetEnvironmentVariable("SYMPHONY_HOST_SETTINGS") ??
                Path.Combine(host.ContentRootPath, "appsettings.json")),
            "codex" => new(Path.Combine(string.IsNullOrWhiteSpace(codexHome)
                ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".codex") : codexHome, "config.toml"), Toml: true),
            "tools" when Managed && configuration["MarketplaceReporting:ToolCatalogPath"] is { } catalog => new(catalog, Catalog: true),
            _ => null
        };
    }

    internal IEnumerable<string> Available => Managed && configuration["MarketplaceReporting:InstalledCodexPath"] is null ? [] : new[] { "codex", "host", "tools" }.Where(key => Resolve(key) is not null);

    internal async Task<IResult> ModelOptions(ModelEdit edit, CancellationToken ct)
    {
        if (!Available.Contains("codex")) return Error(403, "Upgrade this Marketplace installation to enable instance configuration.");
        if (edit.Text is null || Encoding.UTF8.GetByteCount(edit.Text) > MaxBytes)
            return Error(400, "Configuration must be at most 256 KiB.");
        try
        {
            var draft = new CodexModelDraft(edit.Text);
            var current = draft.Read();
            var models = await CodexAgentRunner.ListModelsAsync(ct);
            if (models.Count == 0) return Error(503, "Codex reported no available models. Check its configuration and try again.");
            if (edit.Selection is null) return Results.Ok(new { models, current });
            edit.Selection.Validate(models);
            return Results.Ok(new { text = draft.Apply(current, edit.Selection) });
        }
        catch (InvalidDataException ex) { return Error(400, ex.Message); }
        catch (IOException ex) { return Error(503, ex.Message); }
    }

    internal async Task<IResult> Access(string kind, Edit? edit, bool save, CancellationToken ct)
    {
        var file = Resolve(kind);
        if (file is null) return Results.NotFound();
        if (Managed && configuration["MarketplaceReporting:InstalledCodexPath"] is null)
            return Error(403, "Upgrade this Marketplace installation to enable instance configuration.");
        try
        {
            var path = Path.GetFullPath(file.Path);
            string dir = Path.GetDirectoryName(path)!;
            CheckPath(dir);
            CheckPath(path);
            if (edit is null) return Results.Ok(ToDocument(path, file, await Read(path, file, ct)));
            if (edit.Text is null || Encoding.UTF8.GetByteCount(edit.Text) > MaxBytes)
                return Error(400, "Configuration must be at most 256 KiB.");
            if (string.IsNullOrWhiteSpace(edit.ExpectedRevision)) return Error(428, "Reload the file to obtain its revision.");
            if (save && !Directory.Exists(dir))
            {
                if (OperatingSystem.IsWindows()) Directory.CreateDirectory(dir);
                else Directory.CreateDirectory(dir, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            }
            // Validate catalog and instance TOML against each other under the same write
            // lock so an operator cannot revoke an endpoint during a concurrent TOML save.
            var lockPath = Managed && (file.Toml || file.Catalog) ? Resolve("codex")!.Path + ".edit.lock" : path + ".edit.lock";
            await using var writeLock = save ? await Lock(lockPath, ct) : null;
            var current = await Read(path, file, ct);
            if (WorkflowRevision.Compute(current) != edit.ExpectedRevision)
                return Error(409, "The file changed. Copy your draft or reload the latest revision before saving.");
            var draft = new ConfigText(edit.Text, file.Toml);
            var content = edit.Text.Contains(ConfigText.KeepSecret, StringComparison.Ordinal)
                ? draft.RestoreFrom(new ConfigText(current, file.Toml)) : edit.Text;
            if (kind == "host") ValidateHost(content, Managed);
            else if (Managed) await ValidateWorkerFile(file, content, ct);
            if (!save) return Results.Ok(new { valid = true });
            string temp = Path.Combine(dir, "." + Path.GetFileName(path) + "." + Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                var options = new FileStreamOptions { Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None };
                if (!OperatingSystem.IsWindows()) options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
                await using (var stream = new FileStream(temp, options))
                {
                    await stream.WriteAsync(Encoding.UTF8.GetBytes(content), ct);
                    stream.Flush(flushToDisk: true);
                }
                if (!OperatingSystem.IsWindows() && File.Exists(path)) File.SetUnixFileMode(temp, File.GetUnixFileMode(path));
                if (current != await Read(path, file, ct)) return Error(409, "The file changed during the save. Reload its latest revision.");
                File.Move(temp, path, overwrite: true);
            }
            finally { File.Delete(temp); }
            return Results.Ok(ToDocument(path, file, content));
        }
        catch (InvalidDataException ex) { return Error(400, ex.Message); }
        catch (UnauthorizedAccessException) { return Error(403, "The service account cannot access this configuration file."); }
        catch (IOException) { return Error(503, "The configuration file is busy or unavailable. Try again."); }
    }

    private static void CheckPath(string path)
    {
        if (new FileInfo(path).LinkTarget is not null) throw new InvalidDataException("Configuration paths must not be symbolic links.");
    }

    private static async Task<string> Read(string path, Target file, CancellationToken ct)
    {
        CheckPath(path);
        if (!File.Exists(path)) return file.Toml ? "" : "{}\n";
        if (new FileInfo(path).Length > MaxBytes) throw new InvalidDataException("Configuration exceeds 256 KiB.");
        return await File.ReadAllTextAsync(path, ct);
    }

    private Document ToDocument(string path, Target file, string content)
    {
        var revision = WorkflowRevision.Compute(content);
        try
        {
            var (text, masked) = new ConfigText(content, file.Toml).Mask();
            return new(Path.GetFileName(path), text, revision, masked, Managed);
        }
        catch (InvalidDataException ex)
        {
            // Invalid source cannot be parsed for secrets. The revision still permits a
            // deliberate replacement and fences a simultaneous repair by another editor.
            return new(Path.GetFileName(path), "", revision, false, Managed,
                ex.Message + " Enter a complete replacement to repair this file.");
        }
    }

    private static async Task<FileStream> Lock(string path, CancellationToken ct)
    {
        CheckPath(path);
        var timer = Stopwatch.StartNew();
        while (true)
        {
            ct.ThrowIfCancellationRequested();
            try { return new FileStream(path, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None); }
            catch (IOException) when (timer.Elapsed < TimeSpan.FromSeconds(5)) { await Task.Delay(50, ct); }
        }
    }

    internal static void ValidateHost(string content, bool managed)
    {
        try
        {
            using var input = new MemoryStream(Encoding.UTF8.GetBytes(content));
            using var settings = new ConfigurationBuilder().AddJsonStream(input).Build() as ConfigurationRoot;
            foreach (var (key, value) in settings!.AsEnumerable().Where(p => p.Value is not null))
            {
                if (managed && !key.StartsWith("Logging:LogLevel:", StringComparison.OrdinalIgnoreCase)
                    && !new[] { "Symphony:Polling:IntervalMs", "Symphony:Agent:MaxConcurrentAgents", "Orchestration:LeaseTtlSeconds" }.Contains(key, StringComparer.OrdinalIgnoreCase))
                    throw new InvalidDataException("The Marketplace host file supports log levels, polling and capacity defaults, and coordination lease TTL. Deployment identity, storage and HTTP binding are supplied at startup.");
                if (key.Equals("Orchestration:LeaseTtlSeconds", StringComparison.OrdinalIgnoreCase) &&
                    (!int.TryParse(value, out var ttl) || ttl is < 30 or > 86400))
                    throw new InvalidDataException("LeaseTtlSeconds must be between 30 and 86400.");
                if (key.Equals("Symphony:Polling:IntervalMs", StringComparison.OrdinalIgnoreCase) &&
                    (!int.TryParse(value, out var ms) || ms < 1000))
                    throw new InvalidDataException("IntervalMs must be at least 1000.");
                if (key.Equals("Symphony:Agent:MaxConcurrentAgents", StringComparison.OrdinalIgnoreCase) &&
                    (!int.TryParse(value, out var max) || max <= 0))
                    throw new InvalidDataException("MaxConcurrentAgents must be a positive integer.");
                if (key.StartsWith("Logging:LogLevel:", StringComparison.OrdinalIgnoreCase) &&
                    (!Enum.TryParse<LogLevel>(value, true, out var level) || !string.Equals(level.ToString(), value, StringComparison.OrdinalIgnoreCase)))
                    throw new InvalidDataException("Specify a valid .NET log level.");
                if (key.Equals("Persistence:ConnectionString", StringComparison.OrdinalIgnoreCase))
                    _ = new SqliteConnectionStringBuilder(value);
            }
        }
        catch (Exception ex) when (ex is FormatException or ArgumentException or System.Text.Json.JsonException)
        { throw new InvalidDataException("The host settings contain invalid or duplicate configuration values."); }
    }

    private async Task ValidateWorkerFile(Target target, string content, CancellationToken ct)
    {
        using var process = new Process { StartInfo = new("/usr/bin/python3") { UseShellExecute = false,
            RedirectStandardInput = true, RedirectStandardError = true, RedirectStandardOutput = true } };
        foreach (var arg in new[] { "-I", "-B", "/opt/symphony/workspace_config.py", target.Catalog ? "--validate-catalog" : "--validate-instance" })
            process.StartInfo.ArgumentList.Add(arg);
        process.StartInfo.Environment.Clear();
        process.StartInfo.Environment["SYMPHONY_CODEX_BASELINE"] = configuration["MarketplaceReporting:InstalledCodexPath"];
        process.StartInfo.Environment["SYMPHONY_TOOL_CATALOG"] = configuration["MarketplaceReporting:ToolCatalogPath"];
        process.StartInfo.Environment["CODEX_HOME"] = Path.GetDirectoryName(Resolve("codex")!.Path);
        process.Start();
        try
        {
            var output = process.StandardOutput.ReadToEndAsync(ct);
            await process.StandardInput.WriteAsync(content.AsMemory(), ct);
            process.StandardInput.Close();
            await process.WaitForExitAsync(ct);
            string diagnostic = (await output).Trim();
            if (process.ExitCode != 0) throw new InvalidDataException(diagnostic.Length is > 0 and < 300 ? diagnostic : "The worker rejected the configuration.");
        }
        finally { if (!process.HasExited) process.Kill(entireProcessTree: true); }
    }

    private static IResult Error(int status, string message) => Results.Json(new { error = new { message } }, statusCode: status);
}
