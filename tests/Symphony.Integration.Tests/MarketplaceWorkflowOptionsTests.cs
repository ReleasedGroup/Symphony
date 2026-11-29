using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Symphony.Host.Services;
using Symphony.Infrastructure.Workflows;
using Microsoft.Data.Sqlite;

namespace Symphony.Integration.Tests;

public sealed class MarketplaceWorkflowOptionsTests
{
    [Fact]
    public async Task ReportingEditsAreScopedAtomicAndRevalidated()
    {
        var directory = Directory.CreateTempSubdirectory();
        var policyPath = Path.Combine(directory.FullName, "WORKFLOW.md");
        const string policy = "---\ntracker:\n  kind: github\n  api_key: fixture\n  owner: example\n  repo: example\n---\nApproved maintenance only.";
        await File.WriteAllTextAsync(policyPath, policy);
        var database = Path.Combine(directory.FullName, "options.db");
        var store = new MarketplaceWorkflowOptions(database);
        var builder = WebApplication.CreateBuilder();
        builder.WebHost.UseTestServer();
        builder.Services.AddSingleton<WorkflowLoader>();
        await using var app = builder.Build();
        const string origin = "https://preview.example";
        var proof = Convert.ToHexString(RandomNumberGenerator.GetBytes(32));
        MarketplaceWorkflowOptions.Map(app, store, new MarketplaceGateway(origin,
            Convert.ToHexString(SHA256.HashData(Encoding.ASCII.GetBytes(proof)))), policyPath);
        try
        {
            await app.StartAsync();
            using var client = app.GetTestClient();
            const string route = "/api/v1/reporting-options";
            const string valid = """{"revision":0,"selected":["testSummary"]}""";
            async Task<HttpStatusCode> Put(string text)
            {
                using var body = new StringContent(text, Encoding.UTF8, "application/json");
                body.Headers.ContentLength = Encoding.UTF8.GetByteCount(text);
                using var response = await client.PutAsync(route, body);
                return response.StatusCode;
            }
            Assert.Equal(HttpStatusCode.Forbidden, (await client.GetAsync(route)).StatusCode);
            client.DefaultRequestHeaders.Add("X-Symphony-Options-Proof", proof);
            Assert.Equal(HttpStatusCode.OK, (await client.GetAsync(route)).StatusCode);
            Assert.Equal(HttpStatusCode.Forbidden, await Put(valid));
            client.DefaultRequestHeaders.Add("Origin", "https://different.example");
            Assert.Equal(HttpStatusCode.Forbidden, await Put(valid));
            client.DefaultRequestHeaders.Remove("Origin");
            client.DefaultRequestHeaders.Add("Origin", origin);
            foreach (var field in new[] { "promptTemplate", "frontMatterText", "repo", "labels", "sandbox", "network", "hooks", "command", "secrets", "lease" })
                Assert.Equal(HttpStatusCode.BadRequest, await Put(valid[..^1] + ",\"" + field + "\":true}"));
            foreach (var invalid in new[] { "{}", "{", """{"revision":0,"selected":["raw prompt"]}""",
                """{"revision":0,"selected":["testSummary","testSummary"]}""", """{"revision":0,"selected":[],"selected":[]}""" })
                Assert.Equal(HttpStatusCode.BadRequest, await Put(invalid));
            await File.WriteAllTextAsync(policyPath, "---\ntracker: [\n---\ninvalid");
            Assert.Equal(HttpStatusCode.BadRequest, await Put(valid));
            await File.WriteAllTextAsync(policyPath, policy);
            var results = await Task.WhenAll(Put(valid), Put(valid));
            Assert.Contains(HttpStatusCode.OK, results);
            Assert.Contains(HttpStatusCode.Conflict, results);
            var persisted = new MarketplaceWorkflowOptions(database).Read();
            Assert.Equal(1L, persisted.Revision);
            var definition = new WorkflowLoader().ParseContent(policy, policyPath);
            var effective = MarketplaceWorkflowOptions.Apply(definition, persisted);
            Assert.Same(definition.Runtime, effective.Runtime);
            Assert.Equal(definition.PromptTemplate + "\n\n" + MarketplaceWorkflowOptions.Instructions["testSummary"], effective.PromptTemplate);
            Assert.Equal(policy, await File.ReadAllTextAsync(policyPath));
            using var connection = new SqliteConnection($"Data Source={database}");
            connection.Open();
            using var corrupt = connection.CreateCommand();
            corrupt.CommandText = """UPDATE WorkflowReportOptions SET selected='["unreviewed"]'""";
            corrupt.ExecuteNonQuery();
            Assert.Throws<InvalidDataException>(() => store.Read());
        }
        finally
        {
            await app.StopAsync();
            SqliteConnection.ClearAllPools();
            directory.Delete(true);
        }
    }
}
