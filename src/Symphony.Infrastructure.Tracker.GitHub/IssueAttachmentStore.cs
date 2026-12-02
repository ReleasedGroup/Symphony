using System.Buffers;
using System.Security.Cryptography;
using System.Text.Json;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Tracker.GitHub;

public sealed record StoredAttachment(string Id, string Name, long Size, string Sha256, string Origin);
public static class IssueAttachmentStore
{
    // GitHub accepts videos up to 100 MiB. Stream every upload type without a per-message or text conversion limit.
    public const long MaxBytes = 100L * 1024 * 1024;
    private static void ValidId(string id)
    {
        if (id.Length != 64 || id.Any(c => !(c is >= '0' and <= '9' or >= 'a' and <= 'f')))
            throw new AttachmentException(400, "Select an attachment ID from the assigned issue.");
    }

    public static StoredAttachment? Find(AttachmentScope scope, string id)
    {
        ValidId(id);
        var manifest = Path.Combine(scope.Directory, id, "metadata.json");
        WorkspacePathSafety.EnsureNoReparsePoints(manifest);
        if (!File.Exists(manifest)) return null;
        using var input = File.OpenRead(manifest);
        var stored = JsonSerializer.Deserialize<StoredAttachment>(input);
        if (stored?.Id != id || stored.Size < 0 || stored.Size > MaxBytes || GitHubAttachmentLinks.FileName(stored.Name) != stored.Name)
            throw new AttachmentException(500, "The cached attachment metadata could not be verified.");
        return stored;
    }

    public static string FilePath(AttachmentScope scope, StoredAttachment file)
    {
        var path = Path.Combine(scope.Directory, file.Id, "files", file.Name);
        WorkspacePathSafety.EnsurePathIsWithinRoot(scope.Directory, path);
        return path;
    }

    public static async Task<StoredAttachment> SaveAsync(AttachmentScope scope, GitHubAttachment item, Stream content,
        long? length, string? filename, string origin, CancellationToken ct)
    {
        ValidId(item.Id);
        if (length > MaxBytes) throw new AttachmentException(413, "This file exceeds GitHub's 100 MiB attachment limit.");
        var name = GitHubAttachmentLinks.FileName(string.IsNullOrWhiteSpace(filename) ? item.Name : filename.Trim('"'));
        string staging = scope.Directory + ".partial";
        WorkspacePathSafety.EnsureNoReparsePoints(scope.Directory);
        WorkspacePathSafety.EnsureNoReparsePoints(staging);
        PrivateDirectory(scope.Directory);
        var temp = Path.Combine(staging, Guid.NewGuid().ToString("N"));
        PrivateDirectory(Path.Combine(temp, "files"));
        try
        {
            long size = 0;
            using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            await using (var output = new FileStream(Path.Combine(temp, "files", name), FileMode.CreateNew,
                    FileAccess.Write, FileShare.None, 65536, FileOptions.Asynchronous))
            {
                var buffer = ArrayPool<byte>.Shared.Rent(65536);
                try
                {
                    int count;
                    while ((count = await content.ReadAsync(buffer.AsMemory(0, 65536), ct)) != 0)
                    {
                        size += count;
                        if (size > MaxBytes) throw new AttachmentException(413, "This file exceeds GitHub's 100 MiB attachment limit.");
                        hash.AppendData(buffer, 0, count);
                        await output.WriteAsync(buffer.AsMemory(0, count), ct);
                    }
                }
                finally { ArrayPool<byte>.Shared.Return(buffer, clearArray: true); }
                await output.FlushAsync(ct);
            }
            if (length.HasValue && size != length.Value) throw new AttachmentException(502, "The attachment transfer ended before the full file arrived. Retry the download.");
            var result = new StoredAttachment(item.Id, name, size, Convert.ToHexStringLower(hash.GetHashAndReset()), origin);
            await File.WriteAllTextAsync(Path.Combine(temp, "metadata.json"), JsonSerializer.Serialize(result), ct);
            ct.ThrowIfCancellationRequested();
            try { Directory.Move(temp, Path.Combine(scope.Directory, item.Id)); }
            catch (IOException) when (Directory.Exists(Path.Combine(scope.Directory, item.Id)))
            {
                var existing = Find(scope, item.Id);
                if (existing?.Sha256 != result.Sha256)
                    throw new AttachmentException(409, "A different copy already exists. Remove the saved copy before replacing it.");
                return existing;
            }
            return result;
        }
        finally { if (Directory.Exists(temp)) Directory.Delete(temp, recursive: true); }
    }

    public static void Remove(AttachmentScope scope, string id)
    {
        ValidId(id);
        RemoveDirectory(Path.Combine(scope.Directory, id));
    }

    public static void Cleanup(AttachmentScope scope)
    {
        RemoveDirectory(scope.Directory);
        RemoveDirectory(scope.Directory + ".partial");
    }

    private static void PrivateDirectory(string path)
    {
        if (OperatingSystem.IsWindows()) Directory.CreateDirectory(path);
        else Directory.CreateDirectory(path, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
    }

    private static void RemoveDirectory(string path)
    {
        WorkspacePathSafety.EnsureNoReparsePoints(path);
        if (Directory.Exists(path)) Directory.Delete(path, recursive: true);
    }
}
