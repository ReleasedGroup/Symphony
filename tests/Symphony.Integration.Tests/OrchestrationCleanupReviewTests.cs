using System.Text.Json;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Options;
using Symphony.Core.Abstractions;
using Symphony.Core.Configuration;
using Symphony.Core.Models;
using Symphony.Host.Services;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Workflows;

namespace Symphony.Integration.Tests;

public sealed partial class OrchestrationTickServiceTests
{
    [Theory]
    [Trait("Spec", "17.4")]
    [InlineData("discard", false, true)]
    [InlineData("merged", true, true)]
    [InlineData("merged", false, false)]
    [InlineData("pending", false, false)]
    [InlineData("invalid", false, false)]
    public async Task CleanupWorkerShouldRecoverWithDurableDecisions(string outcome, bool mergedOnGitHub, bool removed)
    {
        var root = Directory.CreateTempSubdirectory("cleanup-worker-").FullName;
        try
        {
            var workflow = BuildWorkflowDefinition(1);
            var tracker = new FakeTrackerClient([BuildIssue("issue-1", "#1", "Closed", null)])
            {
                GraphQlResponse = JsonSerializer.Serialize(new { data = new { repository = new { pullRequest = new
                {
                    merged = mergedOnGitHub, baseRefName = "main", headRefName = "symphony/issue-1-recovery",
                    headRepository = new { nameWithOwner = "released/symphony" },
                    closingIssuesReferences = new { nodes = Array.Empty<object>() }
                } } } })
            };
            var workspace = new FakeWorkspaceManager { ReviewFingerprint = "review-a" };
            var runner = new ReviewRunner(outcome);
            var builder = Microsoft.Extensions.Hosting.Host.CreateApplicationBuilder();
            var services = builder.Services;
            services.AddDbContext<SymphonyDbContext>(o => o.UseSqlite($"Data Source={Path.Combine(root, "test.db")};Pooling=False"));
            services.AddSingleton(TimeProvider.System);
            services.AddSingleton(Options.Create(new ManagedLeaseOptions()));
            services.AddSingleton(Options.Create(new OrchestrationOptions { InstanceId = "instance-1", LeaseName = "poll", LeaseTtlSeconds = 120 }));
            services.AddSingleton<ManagedLeaseRuntime>();
            services.AddScoped<ManagedLeaseService>();
            services.AddScoped<ManagedControlService>();
            services.AddScoped<IOrchestrationCoordinationStore, OrchestrationCoordinationStore>();
            services.AddSingleton<ITrackerClient>(tracker);
            services.AddSingleton<IGitHubTrackerClient>(tracker);
            services.AddSingleton<IWorkflowDefinitionProvider>(new FakeWorkflowDefinitionProvider(workflow));
            services.AddSingleton<IWorkflowPromptRenderer, WorkflowPromptRenderer>();
            services.AddSingleton<IWorkspaceManager>(workspace);
            services.AddSingleton<IIssueExecutionCoordinator>(new FakeIssueExecutionCoordinator(FakeDispatchOutcome.LeaveRunning));
            services.AddSingleton<IAgentRunner>(runner);
            services.AddSingleton<RefreshSignalService>();
            services.AddSingleton<WorkspaceCleanupWorker>();
            services.AddScoped<OrchestrationTickService>();
            using var host = builder.Build();
            await using var scope = host.Services.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<SymphonyDbContext>();
            await db.Database.EnsureCreatedAsync();
            db.WorkspaceRecords.Add(new WorkspaceRecordEntity
            {
                IssueId = "issue-1", IssueIdentifier = "#1", BranchName = "symphony/1", WorkspacePath = "worktree"
            });
            await db.SaveChangesAsync();
            var worker = host.Services.GetRequiredService<WorkspaceCleanupWorker>();
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            await worker.StartAsync(deadline.Token);
            try
            {
                var ticks = scope.ServiceProvider.GetRequiredService<OrchestrationTickService>();
                await ticks.RunStartupCleanupAsync(deadline.Token);
                while (!await db.EventLog.AnyAsync(row => row.EventName == "workspace_cleanup_review", deadline.Token) ||
                       await db.HasLiveWorkerForIssueAsync("issue-1", DateTimeOffset.UtcNow, deadline.Token))
                    await Task.Delay(20, deadline.Token);

                // A fresh reconciliation scope must read the receipt written by the background worker.
                await using var restarted = host.Services.CreateAsyncScope();
                await restarted.ServiceProvider.GetRequiredService<OrchestrationTickService>().RunStartupCleanupAsync(deadline.Token);
                Assert.Equal(!removed, await db.WorkspaceRecords.AnyAsync());
                Assert.Equal(!removed, await db.DispatchClaims.AnyAsync(c => c.Status == "cleanup"));
                Assert.Equal(1, runner.Calls);
                Assert.Equal(removed, workspace.CleanupRequests.Any(r => r.ReviewedFingerprint == "review-a"));
            }
            finally { await worker.StopAsync(CancellationToken.None); }
        }
        finally { Directory.Delete(root, true); }
    }

    private sealed class ReviewRunner(string outcome) : IAgentRunner
    {
        public int Calls { get; private set; }

        public async Task<AgentRunResult> RunIssueAsync(AgentRunRequest request,
            Func<AgentRunUpdate, CancellationToken, Task>? onUpdate = null, CancellationToken cancellationToken = default)
        {
            Calls++;
            Assert.Equal("never", request.ApprovalPolicy);
            Assert.Equal("review-a", request.CleanupReview?.Fingerprint);
            Assert.Contains("fixture Git evidence", request.Prompt);
            Assert.Contains("Prompt body", request.Prompt);
            var text = JsonSerializer.Serialize(new { outcome, reason = "work assessed against current base",
                pullRequest = outcome == "merged" ? 42 : (int?)null });
            await onUpdate!(new AgentRunUpdate("item/completed", DateTimeOffset.UtcNow, DataJson: JsonSerializer.Serialize(
                new { @params = new { item = new { type = "agentMessage", phase = "final_answer", text } } })), cancellationToken);
            return new(true, 0, "", "", TimeSpan.Zero);
        }
    }
}
