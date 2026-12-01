using System.Net.Sockets;
using System.Text.Json;
using Microsoft.AspNetCore.Mvc;

namespace Symphony.Host.Services;

internal static class MarketplaceCredentials
{
    internal sealed record Rotation(string? Mode, string? Value, string? Version, string? ExpectedVersion, string? RequestId);
    private const int FrameLimit = 16384;

    internal static void Map(RouteGroupBuilder configs)
    {
        var routes = configs.MapGroup("/credentials").WithMetadata(new RequestSizeLimitAttribute(FrameLimit));
        routes.MapGet("", (HttpRequest request, IConfiguration config, CancellationToken ct) =>
            Access(config, request, null, null, ct));
        routes.MapPost("/{credential}/rotate", (string credential, Rotation edit, HttpRequest request,
            IConfiguration config, CancellationToken ct) => Access(config, request, credential, edit, ct));
    }

    private static IResult Error(int status, string message) =>
        Results.Json(new { error = new { message } }, statusCode: status);

    private static async Task<IResult> Access(IConfiguration config, HttpRequest request, string? credential, Rotation? edit, CancellationToken ct)
    {
        string? path = config["MarketplaceCredentials:SocketPath"];
        if (path is null || config["MarketplaceReporting:ProofHash"] is null)
            return edit is null ? Results.Ok(new { supported = false }) : Error(409, "Credential rotation is unavailable on this installation.");

        string proof = request.Headers["X-Symphony-Options-Proof"].ToString();
        var frame = new Dictionary<string, string?> { ["action"] = "status", ["proof"] = proof };
        if (edit is not null)
        {
            if (credential is not ("github" or "openai" or "entra") ||
                !Guid.TryParseExact(edit.RequestId, "N", out _) || edit.ExpectedVersion?.Length != 32)
                return Error(400, "Refresh the active credential version before rotating.");
            if (edit.Mode is not ("value" or "stored") || edit.Mode == "value" && (edit.Value?.Length is not (> 0 and <= 4096) || edit.Version is not null)
                || edit.Mode == "stored" && (edit.Version?.Length is not (0 or 32) || edit.Value is not null))
                return Error(400, "Choose a replacement value or a stored Key Vault version.");
            frame["action"] = "rotate";
            frame["credential"] = credential;
            frame["requestId"] = edit.RequestId;
            frame["expectedVersion"] = edit.ExpectedVersion;
            frame["mode"] = edit.Mode;
            frame[edit.Mode == "value" ? "value" : "version"] = edit.Mode == "value" ? edit.Value : edit.Version;
        }
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(65));
        try
        {
            using var socket = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
            await socket.ConnectAsync(new UnixDomainSocketEndPoint(path), deadline.Token);
            using var stream = new NetworkStream(socket);
            var payload = JsonSerializer.SerializeToUtf8Bytes(frame);
            if (payload.Length >= FrameLimit) return Error(400, "The credential request is too large.");
            await stream.WriteAsync(payload, deadline.Token);
            await stream.WriteAsync("\n"u8.ToArray(), deadline.Token);
            socket.Shutdown(SocketShutdown.Send);
            var buffer = new byte[FrameLimit];
            int length = 0;
            while (length < buffer.Length)
            {
                int count = await stream.ReadAsync(buffer.AsMemory(length), deadline.Token);
                if (count == 0) break;
                length += count;
                if (buffer[length - 1] == '\n') break;
            }
            if (length == 0 || length == FrameLimit) throw new InvalidDataException();
            using var reply = JsonDocument.Parse(buffer.AsMemory(0, length));
            if (!reply.RootElement.TryGetProperty("status", out var status) || !status.TryGetInt32(out int code) ||
                code is not (200 or 202 or 400 or 403 or 409 or 422 or 502 or 503) ||
                !reply.RootElement.TryGetProperty("body", out var body) || body.ValueKind != JsonValueKind.Object)
                throw new InvalidDataException();
            return Results.Json(body.Clone(), statusCode: code);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { return Error(504, "The credential request timed out. Refresh rotation status before retrying."); }
        catch (Exception error) when (error is SocketException or IOException or JsonException or InvalidOperationException or InvalidDataException)
        { return Error(503, "The credential service is unavailable. Refresh rotation status before retrying."); }
    }
}
