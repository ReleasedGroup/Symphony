using System.Text.Json;
using System.Text.Json.Nodes;
using Tomlyn;
using Tomlyn.Model;
using Tomlyn.Parsing;
using Tomlyn.Serialization;
using Tomlyn.Syntax;

namespace Symphony.Host.Services;

// Walk parsed keys, including quoted/dotted TOML and nested HTTP header and environment
// tables. Keep each secret at its original key. Environment-variable names remain editable.
internal sealed class ConfigText
{
    internal const string KeepSecret = "__SYMPHONY_KEEP_SECRET__";
    private sealed record Field(string Path, string Value, bool Sensitive, Action<string> Set);
    private readonly List<Field> fields = [];
    private readonly string source;
    private readonly Func<string> serialize;
    internal JsonObject? Object { get; }

    internal ConfigText(string source, bool toml)
    {
        this.source = source;
        if (toml)
        {
            var options = new TomlSerializerOptions { MetadataStore = new TomlMetadataStore() };
            var table = ParseToml(source, options).Table;
            WalkToml(table, "", false);
            serialize = () => TomlSerializer.Serialize(table, options);
        }
        else
        {
            try
            {
                Object = JsonNode.Parse(source, documentOptions: new() { CommentHandling = JsonCommentHandling.Skip, AllowTrailingCommas = true }) as JsonObject
                    ?? throw new InvalidDataException("The configuration must be a JSON object.");
                WalkJson(Object, "", false);
            }
            catch (JsonException ex) { throw new InvalidDataException($"Invalid JSON on line {(ex.LineNumber ?? 0) + 1}."); }
            catch (ArgumentException) { throw new InvalidDataException("JSON keys must be unique."); }
            serialize = () => Object.ToJsonString(new JsonSerializerOptions { WriteIndented = true }) + "\n";
        }
    }

    internal static (DocumentSyntax Syntax, TomlTable Table) ParseToml(string text, TomlSerializerOptions? options = null)
    {
        // DOM deserialization alone can accept duplicate keys. Validate the full TOML document first.
        var syntax = SyntaxParser.Parse(text);
        if (syntax.HasErrors) throw new InvalidDataException($"Invalid TOML on line {syntax.Diagnostics[0].Span.Start.Line + 1}.");
        try
        {
            return (syntax, TomlSerializer.Deserialize<TomlTable>(text, options)!);
        }
        catch (TomlException ex)
        {
            throw new InvalidDataException(ex.Span is { } span ? $"Invalid TOML on line {span.Start.Line + 1}." : "Invalid TOML.");
        }
    }

    private static bool SecretField(string name, string value)
    {
        var key = name.Replace("_", "").Replace("-", "").ToLowerInvariant();
        if (key is "env" or "httpheaders" or "headers" or "authorization") return true;
        if (key == "connectionstring") return value.Contains("password=", StringComparison.OrdinalIgnoreCase);
        if (key.EndsWith("envvar") || key is "envkey" || key.EndsWith("reference") ||
            key.StartsWith("max") || key.EndsWith("tokens")) return false;
        return key.Contains("password") || key.Contains("secret") || key.EndsWith("apikey") ||
            key.EndsWith("token") || key.EndsWith("credential") || key == "proofhash";
    }

    private static string Child(string path, string key) => path + "/" + key.Replace("~", "~0").Replace("/", "~1");

    private void WalkJson(JsonNode? node, string path, bool sensitive)
    {
        if (node is JsonObject obj)
            foreach (var (key, child) in obj.ToArray())
                JsonField(child, Child(path, key), sensitive || SecretField(key, child?.ToString() ?? ""), value => obj[key] = value);
        else if (node is JsonArray array)
            for (int i = 0; i < array.Count; i++)
            {
                int index = i;
                JsonField(array[i], Child(path, i.ToString()), sensitive, value => array[index] = value);
            }
    }

    private void JsonField(JsonNode? node, string path, bool sensitive, Action<string> set)
    {
        if (node is JsonValue scalar && scalar.TryGetValue<string>(out var text))
            fields.Add(new(path, text, sensitive, set));
        else WalkJson(node, path, sensitive);
    }

    private void WalkToml(object node, string path, bool sensitive)
    {
        if (node is TomlTable table)
            foreach (var (key, child) in table.ToArray())
                TomlField(child, Child(path, key), sensitive || SecretField(key, child.ToString() ?? ""), v => table[key] = v);
        else if (node is TomlArray array)
            for (int i = 0; i < array.Count; i++)
            {
                int index = i;
                TomlField(array[i]!, Child(path, i.ToString()), sensitive, v => array[index] = v);
            }
        else if (node is TomlTableArray rows)
            for (int i = 0; i < rows.Count; i++) WalkToml(rows[i], Child(path, i.ToString()), sensitive);
    }

    private void TomlField(object value, string path, bool sensitive, Action<string> set)
    {
        if (value is string text) fields.Add(new(path, text, sensitive, set));
        else WalkToml(value, path, sensitive);
    }

    private Dictionary<string, string> Secrets()
    {
        var literals = fields.Where(f => f.Sensitive && f.Value.Length > 0 && !IsReference(f.Value))
            .Select(f => f.Value).Distinct(StringComparer.Ordinal).ToArray();
        return fields.Where(f => (f.Sensitive && f.Value.Length > 0 && !IsReference(f.Value)) ||
            literals.Any(s => s.Length >= 4 && f.Value.Contains(s, StringComparison.Ordinal)) ||
            LogRoutes.Safe(f.Value) != f.Value).ToDictionary(f => f.Path, f => f.Value);
    }

    private static bool IsReference(string value) => System.Text.RegularExpressions.Regex.IsMatch(value, @"^\$[A-Za-z_][A-Za-z0-9_]*$");

    internal (string Text, bool Masked) Mask()
    {
        var secrets = Secrets();
        foreach (var field in fields.Where(f => secrets.ContainsKey(f.Path))) field.Set(KeepSecret);
        var rendered = secrets.Count == 0 ? source : serialize();
        // Scrub copies in comments too; comments never need to carry credential material.
        foreach (var literal in secrets.Values.Distinct().OrderByDescending(s => s.Length))
            if (literal.Length >= 4) rendered = rendered.Replace(literal, "***", StringComparison.Ordinal);
        var safe = Symphony.Core.Models.SecretRedactor.RedactTokens(rendered,
            Environment.GetEnvironmentVariable("OPENAI_API_KEY"), Environment.GetEnvironmentVariable("GITHUB_TOKEN"),
            Environment.GetEnvironmentVariable("MARKETPLACE_LEASE_KEY"))!;
        return (safe, secrets.Count != 0 || safe != source);
    }

    internal string RestoreFrom(ConfigText current)
    {
        var kept = fields.Where(f => f.Value.Contains(KeepSecret, StringComparison.Ordinal)).ToArray();
        if (kept.Length == 0) return source;
        var originals = current.Secrets();
        foreach (var field in kept)
        {
            if (field.Value != KeepSecret || !originals.TryGetValue(field.Path, out var value))
                throw new InvalidDataException("Keep a masked value at its original key, or supply a replacement.");
            field.Set(value);
        }
        return serialize();
    }
}
