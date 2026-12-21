using Microsoft.EntityFrameworkCore;
using Symphony.Core.Abstractions;
using Symphony.Core.Models;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Integration.Tests;

public sealed partial class OrchestrationTickServiceTests
{
    private sealed class Board : ITrackerProfile, ITrackerClient
    {
        public string Kind => "board";
        public IReadOnlyList<string> AuthenticationEnvironmentNames => ["BOARD_AUTH"];
        public WorkflowTrackerSettings Read(Dictionary<string, object?> provider, Dictionary<string, object?> legacy) =>
            new(Kind, "", "", "", "", null, false, [], [], []);
        public string ResolveCredential(WorkflowTrackerSettings tracker) => "";
        public List<NormalizedIssue> Issues { get; } = [];
        public bool Offline { get; set; }

        public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByStatesAsync(TrackerQuery query,
            IReadOnlyList<string> states, CancellationToken cancellationToken = default)
        {
            Assert.Equal("custom", query.Provider["board_id"]);
            return Task.FromResult<IReadOnlyList<NormalizedIssue>>(Issues.Where(i => states.Contains(i.State)).ToArray());
        }

        public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByIdsAsync(TrackerQuery query,
            IReadOnlyList<string> issueIds, CancellationToken cancellationToken = default) =>
            Offline ? throw new HttpRequestException("fixture") :
                Task.FromResult<IReadOnlyList<NormalizedIssue>>(Issues.Where(i => issueIds.Contains(i.Id)).ToArray());
    }

    [Fact]
    [Trait("Spec", "17.3")]
    public async Task BoardSchedulingUsesOpaqueIdsAndFreshRoutingWithoutGitHubTools()
    {
        var board = new Board();
        var workflow = new WorkflowLoader([board]).ParseContent("""
            ---
            tracker:
              kind: Board
              provider: { board_id: custom }
              active_states: [Queued]
              terminal_states: [Finished]
              required_labels: [" Ready "]
            workspace:
              remote_url: https://example.invalid/source.git
            agent:
              max_concurrent_agents: 2
            ---
            {{ issue.native_ref }} {{ issue.identifier }}
            """, "WORKFLOW.md");
        var item = BuildIssue("Item", "B-1", "Queued", null) with
        {
            Priority = 2, Labels = [" READY "], NativeRef = "ticket/100"
        };
        Assert.Equal("ticket/100 B-1", new WorkflowPromptRenderer().RenderForIssue(workflow, item));
        board.Issues.AddRange([
            item with { Id = "hidden", Identifier = "B-0", Dispatchable = false, Priority = 1 },
            item with { Id = "unlabelled", Identifier = "B-4", Labels = [], Priority = 1 },
            item with { Id = "invalid", Identifier = "B-5", Priority = 0 },
            item with { Id = "unset", Identifier = "B-6", Priority = 5 },
            item,
            item with { Id = "item", Identifier = "B-2", Priority = 1 }
        ]);
        Assert.Null((item with { Priority = -1 }).Priority);
        Assert.Null(board.Issues[2].Priority);
        Assert.Null(board.Issues[3].Priority);
        await using var harness = await TestHarness.CreateAsync(workflow, new FakeTrackerClient([]),
            new FakeIssueExecutionCoordinator(FakeDispatchOutcome.LeaveRunning), extraAdapter: board);
        await harness.Service.RunTickAsync(default);
        Assert.False(harness.Tracker.FetchCandidateIssuesCalled);
        Assert.Equal(["item", "Item"], harness.Coordinator.StartRequests.Select(r => r.Issue.Id));
        board.Offline = true;
        await harness.Service.RunTickAsync(default);
        Assert.Empty(harness.Coordinator.StopRequests);
        board.Offline = false;
        board.Issues.RemoveAll(i => i.Id == "item");
        board.Issues[4] = item with { Dispatchable = false };
        await harness.Service.RunTickAsync(default);
        Assert.Equal(2, harness.Coordinator.StopRequests.Count);
        var lost = await harness.DbContext.Runs.SingleAsync(r => r.IssueId == "item");
        Assert.False(lost.CleanupWorkspaceOnStop);
        Assert.Empty(harness.WorkspaceManager.CleanupRequests);
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public void GitHubProfileAcceptsNestedOptionsAndBlankRequirementsFailClosed()
    {
        var workflow = new WorkflowLoader().ParseContent("""
            ---
            tracker:
              kind: github
              labels: [old]
              required_labels: [new, " "]
              provider:
                repo: project
                owner: example
                api_key: $SYNTHETIC_BOARD_KEY
                milestone: "2"
                extra: { nested: retained }
            ---
            """, "WORKFLOW.md");
        var query = Symphony.Host.Services.OrchestrationTickService.BuildTrackerQuery(workflow, "fixture");
        Assert.Equal("project", query.Repo);
        Assert.Equal("2", query.Milestone);
        Assert.Equal(["SYNTHETIC_BOARD_KEY"], query.SecretEnvironmentNames);
        Assert.True(query.Provider.ContainsKey("extra"));
        Assert.False(workflow.Runtime.Tracker.Allows(BuildIssue("id", "#1", "Open", null) with { Labels = ["new", "old"] }));
    }
}
