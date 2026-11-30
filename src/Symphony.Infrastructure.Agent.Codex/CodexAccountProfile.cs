using System.Diagnostics;
using System.Text.Json;
using Tomlyn;
using Tomlyn.Model;
using Tomlyn.Parsing;

namespace Symphony.Infrastructure.Agent.Codex;

// A connection owns a distinct Codex home. Selecting it is one atomic file replacement.
// An interrupted login can never replace the credentials used by a running worker.
public sealed class CodexAccountProfile(string instanceHome)
{
    public sealed record Connection(Guid Id, string? Email, string Plan);
    public static CodexAccountProfile ForService() => new(
        Environment.GetEnvironmentVariable("CODEX_HOME") is { Length: > 0 } home ? Path.GetFullPath(home) :
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".codex"));
    private string Root => Path.Combine(instanceHome, "symphony-chatgpt");
    private string Active => Path.Combine(Root, "active.json");
    public string Home(Guid id) => Path.Combine(Root, id.ToString("N"));

    public Connection? Selected()
    {
        CheckPath(Root);
        CheckPath(Active);
        try
        {
            var selected = JsonSerializer.Deserialize<Connection>(File.ReadAllText(Active));
            return selected is { Id: var id } && id != Guid.Empty ? selected :
                throw new InvalidDataException("The saved Codex connection is invalid.");
        }
        catch (FileNotFoundException) { return null; }
        catch (DirectoryNotFoundException) { return null; }
        catch (JsonException) { throw new InvalidDataException("The saved Codex connection is invalid."); }
    }

    public bool HasCredential(Guid id)
    {
        CheckPath(Home(id));
        var file = Path.Combine(Home(id), "auth.json");
        CheckPath(file);
        return File.Exists(file);
    }

    public FileStream Acquire()
    {
        PrivateDirectory(Root);
        var lockPath = Path.Combine(Root, "account.lock");
        CheckPath(lockPath);
        return new FileStream(lockPath, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
    }

    public Guid Begin()
    {
        // Recover an enrollment interrupted by a service restart under the same writer lock.
        var pending = Path.Combine(Root, "pending");
        CheckPath(pending);
        if (File.Exists(pending) && Guid.TryParseExact(File.ReadAllText(pending), "N", out var prior))
            Finish(prior);
        var id = Guid.NewGuid();
        AtomicWrite(pending, id.ToString("N"));
        PrivateDirectory(Home(id));
        return id;
    }

    public void Select(Connection account)
    {
        if (!HasCredential(account.Id)) throw new IOException("Codex did not save the ChatGPT connection.");
        AtomicWrite(Active, JsonSerializer.Serialize(account));
    }

    public void Finish(Guid id)
    {
        if (Selected()?.Id != id && Directory.Exists(Home(id)))
        {
            CheckPath(Home(id));
            Directory.Delete(Home(id), recursive: true);
        }
        File.Delete(Path.Combine(Root, "pending"));
    }

    public void Disconnect() => File.Delete(Active);

    internal void ConfigureWorker(ProcessStartInfo info)
    {
        info.Environment.Remove("SYMPHONY_CODEX_CHATGPT");
        if (Selected() is not { } account) return;
        if (!HasCredential(account.Id))
            throw new IOException("Reconnect the ChatGPT account in Symphony’s Codex settings.");
        string source = Path.Combine(instanceHome, "config.toml");
        CheckPath(source);
        string toml = File.Exists(source) ? File.ReadAllText(source) : "";
        TomlTable settings;
        try
        {
            if (SyntaxParser.Parse(toml).HasErrors) throw new InvalidDataException("Check the instance config.toml syntax.");
            settings = TomlSerializer.Deserialize<TomlTable>(toml) ?? new();
        }
        catch (TomlException) { throw new InvalidDataException("Check the instance config.toml syntax."); }
        settings["model_provider"] = "openai";
        settings["forced_login_method"] = "chatgpt";
        settings["cli_auth_credentials_store"] = "file";
        settings.Remove("openai_base_url");
        settings.Remove("chatgpt_base_url");
        if (settings.TryGetValue("model_providers", out var providers) && providers is TomlTable table)
            table.Remove("openai");
        var configPath = Path.Combine(Home(account.Id), "config.toml");
        CheckPath(configPath);
        var effective = TomlSerializer.Serialize(settings);
        if (!File.Exists(configPath) || File.ReadAllText(configPath) != effective)
            AtomicWrite(configPath, effective);
        SetChatGptEnvironment(info, Home(account.Id));
        info.Environment["SYMPHONY_CODEX_CHATGPT"] = "1";
    }

    internal static void SetChatGptEnvironment(ProcessStartInfo info, string home)
    {
        info.Environment["CODEX_HOME"] = home;
        foreach (var key in new[] { "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_APP_SERVER_LOGIN_ISSUER",
                     "CODEX_REFRESH_TOKEN_URL_OVERRIDE", "CODEX_REVOKE_TOKEN_URL_OVERRIDE" })
            info.Environment.Remove(key);
    }

    private static void CheckPath(string path)
    {
        if (new FileInfo(path).LinkTarget is not null) throw new IOException("Invalid Codex account storage path.");
    }

    private static void PrivateDirectory(string path)
    {
        CheckPath(path);
        if (OperatingSystem.IsWindows()) Directory.CreateDirectory(path);
        else Directory.CreateDirectory(path, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
    }

    private static void AtomicWrite(string path, string text)
    {
        CheckPath(path);
        var temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            var options = new FileStreamOptions { Mode = FileMode.CreateNew, Access = FileAccess.Write };
            if (!OperatingSystem.IsWindows()) options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
            using (var file = new FileStream(temp, options))
            {
                file.Write(System.Text.Encoding.UTF8.GetBytes(text));
                file.Flush(flushToDisk: true);
            }
            File.Move(temp, path, overwrite: true);
        }
        finally { File.Delete(temp); }
    }
}
