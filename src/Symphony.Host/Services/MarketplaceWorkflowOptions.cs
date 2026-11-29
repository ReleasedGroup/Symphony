using Microsoft.Data.Sqlite;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

internal sealed class MarketplaceWorkflowOptions(string database)
{
    internal static readonly IReadOnlyDictionary<string, string> Instructions = new Dictionary<string, string>
    {
        ["testSummary"] = "In the handoff, summarize tests actually run and their outcomes.",
        ["documentationSummary"] = "In the handoff, summarize documentation changes, if any.",
        ["handoffDetail"] = "In the handoff, list changed files and any remaining verification steps."
    };

    internal sealed record Snapshot(long Revision, string[] Selected);

    private SqliteConnection Open()
    {
        var connection = new SqliteConnection(new SqliteConnectionStringBuilder { DataSource = database }.ToString());
        connection.Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            CREATE TABLE IF NOT EXISTS WorkflowReportOptions (
              id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL, selected TEXT NOT NULL);
            INSERT OR IGNORE INTO WorkflowReportOptions VALUES (1,0,'[]');
            """;
        command.ExecuteNonQuery();
        return connection;
    }

    internal static string[] Validate(JsonElement selected)
    {
        if (selected.ValueKind != JsonValueKind.Array || selected.GetArrayLength() > Instructions.Count)
            throw new InvalidDataException("selected must be an array of up to three reporting options.");
        var keys = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in selected.EnumerateArray())
        {
            if (item.ValueKind != JsonValueKind.String || !Instructions.ContainsKey(item.GetString()!))
                throw new InvalidDataException("selected contains an unsupported reporting option.");
            if (!keys.Add(item.GetString()!))
                throw new InvalidDataException("selected contains a duplicate reporting option.");
        }
        return Instructions.Keys.Where(keys.Contains).ToArray();
    }

    internal Snapshot Read()
    {
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = "SELECT revision, selected FROM WorkflowReportOptions WHERE id=1";
        using var reader = command.ExecuteReader();
        if (!reader.Read()) throw new InvalidDataException("Workflow reporting settings missing.");
        using var json = JsonDocument.Parse(reader.GetString(1));
        return new Snapshot(reader.GetInt64(0), Validate(json.RootElement));
    }

    internal Snapshot? Save(long revision, JsonElement selected)
    {
        var keys = Validate(selected);
        using var connection = Open();
        using var command = connection.CreateCommand();
        command.CommandText = """
            UPDATE WorkflowReportOptions SET revision=revision+1, selected=$selected
            WHERE id=1 AND revision=$revision
            """;
        command.Parameters.AddWithValue("$revision", revision);
        command.Parameters.AddWithValue("$selected", JsonSerializer.Serialize(keys));
        return command.ExecuteNonQuery() == 1 ? new Snapshot(checked(revision+1), keys) : null;
    }

    internal static WorkflowDefinition Apply(WorkflowDefinition policy, Snapshot snapshot)
    {
        if (snapshot.Selected.Length == 0) return policy;
        return policy with { PromptTemplate = policy.PromptTemplate + "\n\n" +
            string.Join("\n", snapshot.Selected.Select(key => Instructions[key])) };
    }

    internal static void Map(WebApplication app, MarketplaceWorkflowOptions store, string origin, string proofHash, string policyPath)
    {
        bool Authorized(HttpRequest request)
        {
            var value = request.Headers["X-Symphony-Options-Proof"].ToString();
            return value.Length == 64 && CryptographicOperations.FixedTimeEquals(
                SHA256.HashData(Encoding.ASCII.GetBytes(value)), Convert.FromHexString(proofHash));
        }
        const string route = "/api/v1/reporting-options";
        app.MapGet(route, (HttpRequest request) =>
        {
            if (!Authorized(request)) return Results.StatusCode(403);
            var saved = store.Read();
            return Results.Ok(new { saved.Revision, saved.Selected, instructions = Instructions });
        });
        app.MapPut(route, async (HttpRequest request, WorkflowLoader loader, CancellationToken ct) =>
        {
            if (!Authorized(request) || request.Headers.Origin.ToString() != origin)
                return Results.StatusCode(403);
            if (!request.HasJsonContentType()) return Results.StatusCode(415);
            if (request.ContentLength is not > 0 or > 2048) return Results.StatusCode(413);
            try
            {
                using var json = await JsonDocument.ParseAsync(request.Body, cancellationToken: ct);
                var doc = json.RootElement;
                if (doc.ValueKind != JsonValueKind.Object) throw new InvalidDataException("Expected reporting options object.");
                var seen = new HashSet<string>();
                foreach (var field in doc.EnumerateObject())
                    if (field.Name is not ("revision" or "selected") || !seen.Add(field.Name))
                        throw new InvalidDataException("Only revision and selected are editable; policy fields are locked.");
                if (!doc.TryGetProperty("revision", out var rev) || rev.ValueKind != JsonValueKind.Number ||
                    !rev.TryGetInt64(out var revision) || revision < 0 || revision == long.MaxValue)
                    throw new InvalidDataException("revision must be a nonnegative settings revision.");
                if (!doc.TryGetProperty("selected", out var selected)) throw new InvalidDataException("selected is required.");
                var choices = Validate(selected);
                var policy = await File.ReadAllTextAsync(policyPath, ct);
                loader.ParseContent(policy + "\n\n" + string.Join("\n", choices.Select(k => Instructions[k])), policyPath);
                var result = store.Save(revision, selected);
                if (result is null) return Results.Conflict(new { error = new { message = "Settings changed. Reopen the editor to review them." } });
                app.Logger.LogInformation("Marketplace reporting options saved at revision {Revision}: {Choices}", result.Revision, string.Join(",", choices));
                return Results.Ok(result);
            }
            catch (InvalidDataException ex) { return Results.BadRequest(new { error = new { message = ex.Message } }); }
            catch (JsonException) { return Results.BadRequest(new { error = new { message = "Malformed reporting settings JSON." } }); }
            catch (WorkflowLoadException) { return Results.BadRequest(new { error = new { message = "Installed workflow failed validation." } }); }
        });
    }
}
