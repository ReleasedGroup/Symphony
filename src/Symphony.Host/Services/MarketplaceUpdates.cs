using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json;
using Symphony.Core.Metadata;

namespace Symphony.Host.Services;

internal sealed class MarketplaceUpdates(IConfiguration configuration, TimeProvider clock)
{
    internal sealed record Policy(string Channel, string StartUtc, int DurationMinutes);
    internal sealed record Edit(Policy Policy, string ExpectedRevision);
    private static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web);
    private readonly SemaphoreSlim writes = new(1);
    private readonly string? directory = configuration["MarketplaceUpdates:Directory"];
    private static string Installed => SymphonyProductInfo.ReleaseTag ?? SymphonyProductInfo.DisplayVersion;

    internal IResult? CheckResume()
    {
        string? root = directory ?? (configuration["MarketplaceCredentials:SocketPath"] is null ? null : "/run/symphony-updates");
        if (string.IsNullOrWhiteSpace(root)) return null;
        try
        {
            if (configuration["MarketplaceCredentials:SocketPath"] is not null)
            {
                try
                {
                    File.GetAttributes(Path.Combine(root, "public", "credential-switch-in-progress"));
                    return Error(409, "Credential rotation is verifying the instance. Dispatch can resume after verification.");
                }
                catch (FileNotFoundException) { }
            }
            File.GetAttributes(Path.Combine(root, "public", "switch-in-progress"));
            return Results.Conflict(new { error = new { code = "update_in_progress",
                message = "The Marketplace updater is verifying the installation. Dispatch can resume after verification." } });
        }
        catch (FileNotFoundException) { return null; }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return Error(503, "The engine cannot read the Marketplace update state. Check the updater status mount before resuming.");
        }
    }

    internal static void Map(WebApplication app)
    {
        var group = app.MapGroup("/api/v1/updates").AddEndpointFilter(OperatorAccess.Filter);
        group.MapGet("", (MarketplaceUpdates updates, CancellationToken ct) => updates.Access(null, ct));
        group.MapPut("", (Edit edit, MarketplaceUpdates updates, CancellationToken ct) => updates.Access(edit, ct));
    }

    private static bool Valid(Policy? policy) => policy is { Channel: "manual" or "latest" or "patch", DurationMinutes: 60 or 120 or 240 or 360 }
        && TimeOnly.TryParseExact(policy.StartUtc, "HH:mm", CultureInfo.InvariantCulture, DateTimeStyles.None, out _);

    private object? Window(Policy policy)
    {
        if (policy.Channel == "manual") return null;
        var at = clock.GetUtcNow();
        var time = TimeOnly.ParseExact(policy.StartUtc, "HH:mm", CultureInfo.InvariantCulture);
        var start = new DateTimeOffset(at.UtcDateTime.Date + time.ToTimeSpan(), TimeSpan.Zero);
        if (start > at) start = start.AddDays(-1);
        if (start.AddMinutes(policy.DurationMinutes) <= at) start = start.AddDays(1);
        return new { start, end = start.AddMinutes(policy.DurationMinutes) };
    }

    private static IResult Error(int status, string message) =>
        Results.Json(new { error = new { message } }, statusCode: status);

    private async Task<IResult> Access(Edit? edit, CancellationToken ct)
    {
        if (string.IsNullOrWhiteSpace(directory))
            return edit is null ? Results.Ok(new { supported = false, installedVersion = Installed }) :
                Error(409, "The Marketplace updater is unavailable on this host.");
        if (edit is not null && !Valid(edit.Policy))
            return Error(400, "Choose a supported release channel, a UTC time and a maintenance window length.");
        await writes.WaitAsync(ct);
        try
        {
            var path = Path.Combine(directory, "preferences", "policy.json");
            var bytes = await File.ReadAllBytesAsync(path, ct);
            var policy = JsonSerializer.Deserialize<Policy>(bytes, Json);
            if (!Valid(policy)) return Error(503, "The installed update policy could not be read.");
            var revision = Convert.ToHexStringLower(SHA256.HashData(bytes));
            if (edit is not null && edit.Policy != policy)
            {
                if (edit.ExpectedRevision != revision)
                    return Error(409, "Another operator changed the update policy. Reload the settings before saving.");
                policy = edit.Policy;
                bytes = JsonSerializer.SerializeToUtf8Bytes(policy, Json);
                var temp = path + "." + Guid.NewGuid().ToString("N");
                try
                {
                    await using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    {
                        await file.WriteAsync(bytes, ct);
                        file.Flush(flushToDisk: true);
                    }
                    File.Move(temp, path, overwrite: true);
                }
                finally { File.Delete(temp); }
                revision = Convert.ToHexStringLower(SHA256.HashData(bytes));
            }

            var statusPath = Path.Combine(directory, "public", "status.json");
            JsonElement? status = File.Exists(statusPath)
                ? JsonSerializer.Deserialize<JsonElement>(await File.ReadAllBytesAsync(statusPath, ct)) : null;
            return Results.Ok(new { supported = true, installedVersion = Installed, policy, revision, window = Window(policy!), status });
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException)
        {
            return Error(503, "The Marketplace updater’s files are unavailable. Check the updater service on this VM.");
        }
        finally { writes.Release(); }
    }
}
