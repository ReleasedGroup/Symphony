using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Extensions.Logging.Abstractions;
using Symphony.Core.Abstractions;
using Symphony.Core.Models;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Agent.Codex;

namespace Symphony.Integration.Tests;

public sealed partial class CodexAgentRunnerTests
{
    [Fact]
    public void CleanupGrantMatchesMarketplacePublisherWireFormat()
    {
        var query = new TrackerQuery("fixture", "fixture-key", "example", "fixture", ["Open"], [], null);
        var request = new AgentRunRequest("fixture-id", "#11", "Cleanup", "worktree", "", "codex app-server", 60_000, 1,
            "never", "workspace-write", "workspace-write", 5000, query, false)
        { CleanupReview = new WorkspaceCleanupReview("fingerprint", "", "main") };
        Assert.Equal("1830000060.af4a70200f781c0139b3ca0712313791785f907bd0570050682fbfe69705be8d",
            CodexAgentRunner.CreateCleanupGrant(request, DateTimeOffset.FromUnixTimeSeconds(1830000000)));
    }

    private const int AppServerHarnessReadTimeoutMs = 60_000;

    [Fact]
    [Trait("Spec", "17.5")]
    public async Task RunIssueAsync_CancellationShouldKillProcessTreePromptly()
    {
        var workspace = Directory.CreateTempSubdirectory("symphony-cancel-");
        var runner = CreateRunner();
        var started = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
        var childPidPath = Path.Combine(workspace.FullName, "child.pid");
        var command = RuntimeInformation.IsOSPlatform(OSPlatform.Windows)
            ? "powershell -NoProfile -Command \"Set-Content -Path child.pid.tmp -Value $PID; Move-Item -LiteralPath child.pid.tmp -Destination child.pid; Start-Sleep -Seconds 30\""
            : "sh -c 'echo $$ > child.pid.tmp && mv child.pid.tmp child.pid && sleep 30'";
        using var cancellation = new CancellationTokenSource();
        try
        {
            var run = runner.RunIssueAsync(
                CreateRequest("id-cancel", "#cancel", workspace.FullName, command, 30_000),
                (update, _) =>
                {
                    if (update.EventType == "process_started" && update.CodexAppServerPid.HasValue)
                    {
                        started.TrySetResult(update.CodexAppServerPid.Value);
                    }

                    return Task.CompletedTask;
                },
                cancellation.Token);
            var processId = await started.Task.WaitAsync(TimeSpan.FromSeconds(5));
            Assert.True(SpinWait.SpinUntil(() => File.Exists(childPidPath), TimeSpan.FromSeconds(15)));
            var childProcessId = int.Parse(File.ReadAllText(childPidPath).Trim());
            cancellation.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => run);
            foreach (var id in new[] { processId, childProcessId })
            {
                Assert.True(SpinWait.SpinUntil(() =>
                {
                    try
                    {
                        using var process = Process.GetProcessById(id);
                        return process.HasExited;
                    }
                    catch (ArgumentException)
                    {
                        return true;
                    }
                }, TimeSpan.FromSeconds(5)));
            }
        }
        finally
        {
            SpinWait.SpinUntil(() =>
            {
                if (!Directory.Exists(workspace.FullName))
                {
                    return true;
                }

                try
                {
                    workspace.Delete(recursive: true);
                    return true;
                }
                catch (IOException)
                {
                    return false;
                }
            }, TimeSpan.FromSeconds(5));
        }
    }

    [Fact]
    public async Task RunIssueAsync_ShouldUsePropertyParameterNamesForValidationErrors()
    {
        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner"));
        var runner = CreateRunner();

        var ex = await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.RunIssueAsync(CreateRequest("id-0", "#0", workspace.FullName, string.Empty, 30_000)));

        Assert.Equal("Command", ex.ParamName);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldExecuteCommandInWorkspace()
    {
        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner"));
        var runner = CreateRunner();

        var result = await runner.RunIssueAsync(CreateRequest("id-1", "#1", workspace.FullName, EchoCommand(), 30_000));

        Assert.True(result.Success, result.Stderr);
        Assert.Equal(0, result.ExitCode);
        Assert.Contains("symphony-runner-ok", result.Stdout, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldFailWhenCommandTimesOut()
    {
        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner"));
        var runner = CreateRunner();

        var result = await runner.RunIssueAsync(CreateRequest("id-2", "#2", workspace.FullName, SleepCommand(), 200));

        Assert.False(result.Success);
        Assert.Equal("turn_timeout", result.ErrorCode);
        Assert.Contains("timed out", result.Stderr, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldCapCapturedOutput()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner"));
        var runner = CreateRunner();

        var result = await runner.RunIssueAsync(CreateRequest("id-3", "#3", workspace.FullName, LargeOutputCommand(), 30_000));

        Assert.True(result.Success);
        Assert.Contains("truncated", result.Stdout, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldCompleteTurnWhenAppServerEmitsCompletionEvent()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var updates = new List<AgentRunUpdate>();
        var runner = CreateRunner();
        using var harness = CreateAppServerHarness(StandardCompletionScript());

        var result = await runner.RunIssueAsync(
            CreateRequest("id-4", "#4", harness.WorkspacePath, harness.Command, 30_000),
            (update, _) =>
            {
                updates.Add(update);
                return Task.CompletedTask;
            });

        Assert.True(result.Success, result.Stderr);
        Assert.Contains("\"turn/completed\"", result.Stdout, StringComparison.OrdinalIgnoreCase);
        Assert.Contains(updates, update => update.EventType == "turn_completed");
    }

    [Fact]
    public async Task RunIssueAsync_ShouldDeriveTotalTokensFromAbsoluteUsagePayloadsWithoutExplicitTotals()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "notification",
              "params": {
                "message": "counting",
                "totalTokenUsage": {
                  "inputTokens": 11,
                  "outputTokens": 7
                }
              }
            }
            """);

        Assert.Equal(11, update.InputTokens);
        Assert.Equal(7, update.OutputTokens);
        Assert.Equal(18, update.TotalTokens);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldReadAbsoluteTotalsFromThreadTokenUsageUpdatedPayloads()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "thread/tokenUsage/updated",
              "params": {
                "input_tokens": 11,
                "output_tokens": 7,
                "total_tokens": 18
              }
            }
            """);

        Assert.Equal("thread/tokenUsage/updated", update.EventType);
        Assert.Equal(11, update.InputTokens);
        Assert.Equal(7, update.OutputTokens);
        Assert.Equal(18, update.TotalTokens);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldReadCurrentAppServerThreadTokenUsageShape()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "thread/tokenUsage/updated",
              "params": {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "tokenUsage": {
                  "total": {
                    "inputTokens": 110,
                    "cachedInputTokens": 40,
                    "outputTokens": 70,
                    "reasoningOutputTokens": 30,
                    "totalTokens": 180
                  },
                  "last": {
                    "inputTokens": 11,
                    "cachedInputTokens": 4,
                    "outputTokens": 7,
                    "reasoningOutputTokens": 3,
                    "totalTokens": 18
                  },
                  "modelContextWindow": 258400
                }
              }
            }
            """);

        Assert.Equal(110, update.InputTokens);
        Assert.Equal(70, update.OutputTokens);
        Assert.Equal(180, update.TotalTokens);
        Assert.False(update.TokenUsageIsDelta);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldIgnoreGenericUsageOnOrdinaryEvents()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "notification",
              "params": {
                "message": "done",
                "usage": {
                  "input_tokens": 11,
                  "output_tokens": 7,
                  "total_tokens": 18
                }
              }
            }
            """);

        Assert.Null(update.InputTokens);
        Assert.Null(update.OutputTokens);
        Assert.Null(update.TotalTokens);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldReadDeltaUsageFromTurnCompletedPayloads()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "turn/completed",
              "params": {
                "message": "done",
                "usage": {
                  "input_tokens": 11,
                  "output_tokens": 7,
                  "total_tokens": 18
                }
              }
            }
            """);

        Assert.Equal(11, update.InputTokens);
        Assert.Equal(7, update.OutputTokens);
        Assert.Equal(18, update.TotalTokens);
        Assert.True(update.TokenUsageIsDelta);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldReadGenericUsageFromThreadTokenUsageUpdatedPayloads()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "thread/tokenUsage/updated",
              "params": {
                "usage": {
                  "input_tokens": 11,
                  "output_tokens": 7,
                  "total_tokens": 18
                }
              }
            }
            """);

        Assert.Equal(11, update.InputTokens);
        Assert.Equal(7, update.OutputTokens);
        Assert.Equal(18, update.TotalTokens);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldClampDerivedTotalTokensToIntMaxValue()
    {
        var update = CreateProtocolUpdate($$"""
            {
              "method": "notification",
              "params": {
                "message": "counting",
                "totalTokenUsage": {
                  "inputTokens": {{int.MaxValue}},
                  "outputTokens": 1
                }
              }
            }
            """);

        Assert.Equal(int.MaxValue, update.InputTokens);
        Assert.Equal(1, update.OutputTokens);
        Assert.Equal(int.MaxValue, update.TotalTokens);
    }

    [Fact]
    public void CreateProtocolUpdate_ShouldNotDeriveTotalTokensFromNegativeUsageValues()
    {
        var update = CreateProtocolUpdate("""
            {
              "method": "notification",
              "params": {
                "message": "counting",
                "totalTokenUsage": {
                  "inputTokens": -1,
                  "outputTokens": 7
                }
              }
            }
            """);

        Assert.Equal(-1, update.InputTokens);
        Assert.Equal(7, update.OutputTokens);
        Assert.Null(update.TotalTokens);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    [Trait("Spec", "17.5")]
    public async Task RunIssueAsync_ShouldReuseThreadAcrossContinuationTurnsUntilIssueStopsBeingEligible(bool removeLabel)
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var tracker = new SequencedTrackerClient(removeLabel ? ["Open", "Open"] : ["Open", "Closed"],
            filterResults: removeLabel ? [true, false] : null);
        var runner = CreateRunner(tracker);
        using var harness = CreateAppServerHarness(StandardCompletionScript());

        var result = await runner.RunIssueAsync(
            CreateRequest(
                "id-5",
                "#5",
                harness.WorkspacePath,
                harness.Command,
                30_000,
                maxTurns: 3,
                trackerQuery: CreateTrackerQuery() with { Labels = removeLabel ? ["symphony-test"] : [] }));

        Assert.True(result.Success, result.Stderr);
        Assert.Equal(2, tracker.RefreshCount);
        Assert.Equal(2, CountOccurrences(result.Stdout, "\"turn/completed\""));
    }

    [Fact]
    public async Task RunIssueAsync_ShouldAutoApproveSupportedRequestsAndExecuteGithubGraphQlTool()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var tracker = new SequencedTrackerClient(["Closed"]);
        var updates = new List<AgentRunUpdate>();
        var runner = CreateRunner(tracker);
        using var harness = CreateAppServerHarness(ApprovalAndToolScript());

        var result = await runner.RunIssueAsync(
            CreateRequest(
                "id-6",
                "#6",
                harness.WorkspacePath,
                harness.Command,
                30_000,
                maxTurns: 1,
                trackerQuery: CreateTrackerQuery()),
            (update, _) =>
            {
                updates.Add(update);
                return Task.CompletedTask;
            });

        Assert.True(result.Success, result.Stderr);
        Assert.Contains(updates, update => update.EventType == "approval_auto_approved");
        Assert.Contains(updates, update => update.EventType == "tool_call_succeeded");
        Assert.Contains(updates, update => !string.IsNullOrWhiteSpace(update.RateLimitsJson));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MarketplaceRun_ShouldHandleMcpConfirmationsAndKeepGraphQlPrivate(bool requiresInput)
    {
        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner")).FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        using var harness = new AppServerHarness(workspace, $"{python} -u fake-app-server.py {requiresInput}");
        await File.WriteAllTextAsync(Path.Combine(workspace, "fake-app-server.py"), """
            import json, sys
            def send(message):
                print(json.dumps(message), flush=True)
            for line in sys.stdin:
                request = json.loads(line)
                method = request["method"]
                if method == "initialize":
                    assert not request["params"]["capabilities"].get("tools")
                    send({"id": request["id"], "result": {}})
                elif method == "thread/start":
                    assert not request["params"]["tools"]
                    send({"id": request["id"], "result": {"thread": {"id": "thread-1"}}})
                elif method == "turn/start":
                    send({"id": request["id"], "result": {"turn": {"id": "turn-1"}}})
                    send({"id": 8, "method": "mcpServer/elicitation/request", "params": {
                        "serverName": "symphony_workspace", "mode": "form",
                        "_meta": {"codex_approval_kind": "mcp_tool_call"},
                        "requestedSchema": {"type": "object", "properties":
                            {"account": {"type": "string"}} if sys.argv[1] == "True" else {}}}})
                    reply = json.loads(sys.stdin.readline())
                    assert reply["id"] == 8 and reply["result"] == {"action": "accept", "content": {}}
                    send({"id": "tool-1", "method": "item/tool/call", "params": {
                        "name": "github_graphql", "input": {"query": "query { viewer { login } }"}}})
                    reply = json.loads(sys.stdin.readline())["result"]
                    assert not reply["success"] and reply["error"] == "unsupported_tool_call"
                    send({"method": "turn/completed", "params": {"message": "done"}})
                elif method == "shutdown":
                    send({"id": request["id"], "result": {}})
                    break
            """);
        var tracker = new SequencedTrackerClient(["Closed"]);
        var request = CreateRequest("reviewed", "#17", workspace, harness.Command, 30_000, maxTurns: 2,
            trackerQuery: CreateTrackerQuery()) with { AllowProviderTools = false };
        var result = await CreateRunner(tracker).RunIssueAsync(request);
        if (requiresInput)
        {
            Assert.False(result.Success);
            Assert.Equal("turn_input_required", result.ErrorCode);
            return;
        }
        Assert.True(result.Success, result.Stderr);
        Assert.Equal(0, tracker.GraphQlCalls);
        Assert.True(tracker.RefreshCount > 0);
    }

    [Fact]
    [Trait("Spec", "17.5")]
    public async Task MarketplaceIssue_AdvertisesAttachmentToolsAndKeepsTheirBytesOutOfEvents()
    {
        var workspace = Directory.CreateTempSubdirectory("symphony-attachments-tool-").FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        using var harness = new AppServerHarness(workspace, $"{python} -u attachments-app-server.py");
        await File.WriteAllTextAsync(Path.Combine(workspace, "attachments-app-server.py"), """
            import json, sys
            def send(x): print(json.dumps(x), flush=True)
            for line in sys.stdin:
                req = json.loads(line)
                method = req["method"]
                if method == "initialize":
                    assert req["params"]["capabilities"]["experimentalApi"]
                    send({"id":req["id"],"result":{}})
                elif method == "thread/start":
                    names = [t["name"] for t in req["params"]["dynamicTools"]]
                    assert names == ["workspace_refresh_base","github_list_attachments","github_download_attachment","github_read_attachment"]
                    send({"id":req["id"],"result":{"thread":{"id":"thread"}}})
                elif method == "turn/start":
                    send({"id":req["id"],"result":{"turn":{"id":"turn"}}})
                    for tool in names[1:]:
                        send({"id":"tool","method":"item/tool/call","params":{"threadId":"thread","turnId":"turn","tool":tool,"arguments":{}}})
                        r=json.loads(sys.stdin.readline())["result"]
                        assert r["success"] and r["contentItems"][0]["text"]=="disposable-file-bytes"
                        send({"method":"item/completed","params":{"item":{"type":"dynamicToolCall","tool":tool,"contentItems":r["contentItems"]}}})
                    send({"method":"turn/completed","params":{"turn":{"id":"turn","status":"completed"}}})
                elif method == "shutdown":
                    send({"id":req["id"],"result":{}})
                    break
            """);
        var updates = new List<AgentRunUpdate>();
        var request = CreateRequest("fixture-att", "#7", workspace, harness.Command, 30000, maxTurns: 1) with
        {
            AllowProviderTools = false,
            RefreshWorkspaceBaseAsync = _ => Task.FromResult(new WorkspaceBaseRefreshResult(true, "Ready")),
            IssueAttachmentsAsync = (_, _, _) => Task.FromResult(new AgentAttachmentContent("disposable-file-bytes"))
        };
        var result = await CreateRunner().RunIssueAsync(request, (update, _) => { updates.Add(update); return Task.CompletedTask; });
        Assert.True(result.Success, result.Stderr);
        Assert.Equal(3, updates.Count(x => x.EventType == "tool_call_succeeded"));
        Assert.DoesNotContain(updates, u => (u.Message + u.DataJson).Contains("disposable-file-bytes"));
        Assert.DoesNotContain("disposable-file-bytes", result.Stdout);
    }

    [Fact]
    [Trait("Spec", "17.5")]
    public async Task MarketplaceIssue_CanRefreshItsAssignedWorktreeWithoutSupplyingGitArguments()
    {
        var workspace = Directory.CreateTempSubdirectory("symphony-workspace-tool-").FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        using var harness = new AppServerHarness(workspace, $"{python} -u refresh-app-server.py");
        await File.WriteAllTextAsync(Path.Combine(workspace, "refresh-app-server.py"), """
            import json, sys
            def send(message):
                print(json.dumps(message), flush=True)
            def refresh(arguments):
                send({"id": "refresh", "method": "item/tool/call", "params": {
                    "threadId": "thread", "turnId": "turn", "tool": "workspace_refresh_base", "arguments": arguments}})
                return json.loads(sys.stdin.readline())["result"]
            for line in sys.stdin:
                request = json.loads(line)
                method = request["method"]
                if method == "initialize":
                    assert request["params"]["capabilities"]["experimentalApi"]
                    send({"id": request["id"], "result": {}})
                elif method == "thread/start":
                    tools = request["params"]["dynamicTools"]
                    assert [tool["name"] for tool in tools] == ["workspace_refresh_base"]
                    assert tools[0]["inputSchema"]["additionalProperties"] is False
                    assert not request["params"]["tools"]
                    send({"id": request["id"], "result": {"thread": {"id": "thread"}}})
                elif method == "turn/start":
                    send({"id": request["id"], "result": {"turn": {"id": "turn"}}})
                    assert refresh({"ref": "another-branch", "path": "../other"})["success"] is False
                    current = refresh({})
                    assert current["success"] and current["contentItems"][0]["text"] == "Base is current."
                    preserved = refresh({})
                    assert not preserved["success"] and "overlap" in preserved["contentItems"][0]["text"]
                    failed = refresh({})
                    assert not failed["success"] and "private-remote" not in json.dumps(failed)
                    send({"method": "turn/completed", "params": {"turn": {"id": "turn", "status": "completed"}}})
                elif method == "shutdown":
                    send({"id": request["id"], "result": {}})
                    break
            """);
        var calls = 0;
        var request = CreateRequest("refresh", "#36", workspace, harness.Command, 30_000, maxTurns: 1) with
        {
            AllowProviderTools = false,
            RefreshWorkspaceBaseAsync = token =>
            {
                token.ThrowIfCancellationRequested();
                return ++calls switch
                {
                    1 => Task.FromResult(new WorkspaceBaseRefreshResult(true, "Base is current.")),
                    2 => Task.FromResult(new WorkspaceBaseRefreshResult(false, "Local files overlap.")),
                    _ => throw new InvalidOperationException("could not fetch private-remote")
                };
            }
        };
        var result = await CreateRunner().RunIssueAsync(request);
        Assert.True(result.Success, result.Stderr);
        Assert.Equal(3, calls);
    }

    [Theory]
    [InlineData(true, "symphony_workspace", "waiting_for_checks", 1)]
    [InlineData(true, "symphony_workspace", "draft", 1)]
    [InlineData(true, "symphony_workspace", "checks_failed", 1)]
    [InlineData(true, "symphony_workspace", "unsupported_conflict", 1)]
    [InlineData(true, "symphony_workspace", "conflicts", 2)]
    [InlineData(true, "symphony_workspace", "behind", 2)]
    [InlineData(true, "symphony_workspace", "applied", 2)]
    [InlineData(true, "other_server", "waiting_for_checks", 2)]
    [InlineData(false, "symphony_workspace", "waiting_for_checks", 2)]
    [Trait("Spec", "17.4")]
    public async Task MarketplaceRun_ShouldReleaseTheWorkerOnlyForItsDeferredMerge(
        bool marketplace, string server, string mergeState, int turns)
    {
        var workspace = Directory.CreateTempSubdirectory("symphony-merge-").FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        using var harness = new AppServerHarness(workspace, $"{python} -u merge-app-server.py {server} {mergeState}");
        await File.WriteAllTextAsync(Path.Combine(workspace, "merge-app-server.py"), """
            import json, sys
            def send(value): print(json.dumps(value), flush=True)
            for line in sys.stdin:
                msg = json.loads(line)
                method = msg['method']
                if 'id' not in msg: continue
                result = {'thread': {'id':'thread-1'}} if method=='thread/start' else (
                         {'turn': {'id':'turn-1'}} if method=='turn/start' else {})
                send({'id':msg['id'], 'result':result})
                if method=='shutdown': break
                if method=='turn/start':
                    for state in ('waiting_for_checks', sys.argv[2]):
                        send({'method':'item/completed', 'params':{'item':{'type':'mcpToolCall', 'status':'completed',
                             'server':sys.argv[1], 'tool':'github_merge_conflicts' if state=='unsupported_conflict' else 'github_resume_work',
                             'result':{'structuredContent':{'symphonyMergeState':state}}}}})
                    send({'method':'turn/completed','params':{'message':'done'}})
            """);
        var request = CreateRequest("merge", "#19", workspace, harness.Command, 30_000, maxTurns: 2) with
        { YieldForMarketplaceMerge = marketplace };
        var updates = new List<AgentRunUpdate>();
        var result = await CreateRunner(new SequencedTrackerClient(["Open"])).RunIssueAsync(request, (update, _) =>
        {
            updates.Add(update);
            return Task.CompletedTask;
        });
        Assert.True(result.Success, result.Stderr);
        Assert.Equal(turns == 1, result.WaitingForPullRequestChecks);
        Assert.Equal(turns, updates.Count(update => update.EventType == "session_started"));
        var expectedEvent = mergeState switch
        {
            "draft" => "pull_request_is_draft",
            "checks_failed" => "pull_request_checks_failed",
            "unsupported_conflict" => "pull_request_resolution_unavailable",
            _ => "waiting_for_pull_request_checks"
        };
        Assert.Equal(turns == 1, updates.Any(update => update.EventType == expectedEvent));
    }

    [Fact]
    public async Task RunIssueAsync_ShouldClassifySupportedToolFailuresAsToolCallFailed()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var tracker = new SequencedTrackerClient(
            ["Closed"],
            new GitHubGraphQlExecutionResult(
                false,
                "{\"errors\":[{\"message\":\"boom\"}]}",
                "github_graphql_errors",
                "GraphQL request failed."));
        var updates = new List<AgentRunUpdate>();
        var runner = CreateRunner(tracker);
        using var harness = CreateAppServerHarness(ToolFailureScript());

        var result = await runner.RunIssueAsync(
            CreateRequest(
                "id-6b",
                "#6b",
                harness.WorkspacePath,
                harness.Command,
                30_000,
                maxTurns: 1,
                trackerQuery: CreateTrackerQuery()),
            (update, _) =>
            {
                updates.Add(update);
                return Task.CompletedTask;
            });

        Assert.True(result.Success, result.Stderr);
        Assert.Contains(updates, update => update.EventType == "tool_call_failed");
        Assert.DoesNotContain(updates, update => update.EventType == "unsupported_tool_call");
    }

    [Fact]
    public async Task RunIssueAsync_ShouldFailWhenTurnRequestsUserInput()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var runner = CreateRunner(new SequencedTrackerClient(["Open"]));
        using var harness = CreateAppServerHarness(UserInputScript());

        var result = await runner.RunIssueAsync(
            CreateRequest(
                "id-7",
                "#7",
                harness.WorkspacePath,
                harness.Command,
                30_000,
                trackerQuery: CreateTrackerQuery()));

        Assert.False(result.Success);
        Assert.Equal("turn_input_required", result.ErrorCode);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldBufferPartialStdoutLinesUntilTheyComplete()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var runner = CreateRunner(new SequencedTrackerClient(["Closed"]));
        using var harness = CreateAppServerHarness(PartialLineCompletionScript());

        var result = await runner.RunIssueAsync(
            CreateRequest(
                "id-8",
                "#8",
                harness.WorkspacePath,
                harness.Command,
                30_000,
                trackerQuery: CreateTrackerQuery()));

        Assert.True(result.Success, result.Stderr);
        Assert.Contains("\"turn/completed\"", result.Stdout, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task RunIssueAsync_ShouldFailImmediatelyWhenCompletedTurnHasFailedStatus()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var tracker = new SequencedTrackerClient(["Open", "Open", "Open"]);
        var runner = CreateRunner(tracker);
        using var harness = CreateAppServerHarness(FailedCompletionScript());
        var updates = new List<AgentRunUpdate>();
        var result = await runner.RunIssueAsync(
            CreateRequest("id-failed", "#failed", harness.WorkspacePath, harness.Command,
                30_000, maxTurns: 3, trackerQuery: CreateTrackerQuery()),
            (update, _) => { updates.Add(update); return Task.CompletedTask; });

        Assert.False(result.Success);
        Assert.Equal("turn_failed", result.ErrorCode);
        Assert.Contains("model unavailable", result.Stderr, StringComparison.OrdinalIgnoreCase);
        Assert.Contains(updates, update => update.EventType == "turn_failed");
        Assert.Equal(0, tracker.RefreshCount);
        Assert.Equal(1, CountOccurrences(result.Stdout, "\"turn/completed\""));
    }

    [Fact]
    public async Task RunIssueAsync_ShouldTreatInterruptedCompletionAsCancellation()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var runner = CreateRunner();
        using var harness = CreateAppServerHarness(FailedCompletionScript()
            .Replace("status = 'failed'", "status = 'interrupted'", StringComparison.Ordinal));
        var result = await runner.RunIssueAsync(
            CreateRequest("id-interrupted", "#interrupted", harness.WorkspacePath, harness.Command, 30_000));

        Assert.False(result.Success);
        Assert.Equal("turn_cancelled", result.ErrorCode);
    }

    [Fact]
    public void CodexModelSelector_ShouldUseAccountDefaultWhenSelectedModelIsUnavailable()
    {
        using var catalog = JsonDocument.Parse("""
            {"result":{"data":[{"id":"gpt-6-astra","isDefault":true,"hidden":false},
            {"id":"gpt-5.5","isDefault":false,"hidden":false}],"nextCursor":null}}
            """);
        var pages = new[] { CodexModelSelector.ParsePage(catalog.RootElement)! };
        Assert.Equal("gpt-6-astra", CodexModelSelector.SelectOverride(pages, "gpt-6-sol"));
        Assert.Null(CodexModelSelector.SelectOverride(pages, "gpt-5.5"));
    }

    [Fact]
    public async Task RunIssueAsync_ShouldUseDefaultModelFromPaginatedCatalog()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        using var harness = CreateAppServerHarness(PaginatedModelFallbackScript());
        var updates = new List<AgentRunUpdate>();
        var result = await CreateRunner().RunIssueAsync(
            CreateRequest("model-fallback", "#model-fallback", harness.WorkspacePath,
                harness.Command + " codex app-server", 30_000),
            (update, _) => { updates.Add(update); return Task.CompletedTask; });

        Assert.True(result.Success, result.Stderr);
        Assert.Contains(updates, update => update.EventType == "model_fallback_selected" &&
            update.Message?.Contains("gpt-6-astra", StringComparison.Ordinal) == true);
        Assert.Contains(updates, update => update.EventType == "session_started" && update.ThreadId == "thread-2");
    }

    [Fact]
    public async Task RunIssueAsync_ShouldPreserveModelDiscoveryTransportFailure()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        using var harness = CreateAppServerHarness("""
            while (($line = [Console]::In.ReadLine()) -ne $null) {
                $request = $line | ConvertFrom-Json
                if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{} } | ConvertTo-Json -Compress; continue }
                if ($request.method -eq 'model/list') { exit 0 }
            }
            """);
        var result = await CreateRunner().RunIssueAsync(
            CreateRequest("model-transport", "#model-transport", harness.WorkspacePath,
                harness.Command + " codex app-server", 30_000));

        Assert.False(result.Success);
        Assert.Equal("subprocess_exit", result.ErrorCode);
    }

    [RealCodexCliFact]
    public async Task RunIssueAsync_ShouldCompleteWithInstalledCodexCli_WhenEnabled()
    {
        var workspace = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"symphony-real-codex-{Guid.NewGuid():N}"));
        try
        {
            var updates = new List<AgentRunUpdate>();
            var runner = CreateRunner();
            var request = CreateRequest("real-codex", "#real-codex", workspace.FullName,
                "codex app-server", 120_000) with
            {
                Prompt = "Reply exactly OK. Do not run tools or change files."
            };
            var result = await runner.RunIssueAsync(request,
                (update, _) => { updates.Add(update); return Task.CompletedTask; });

            Assert.True(result.Success, result.Stderr);
            Assert.Contains(updates, update => update.EventType == "turn_completed");
            Assert.Contains(updates, update => update.TotalTokens > 0 || update.InputTokens > 0);
        }
        finally
        {
            Directory.Delete(workspace.FullName, recursive: true);
        }
    }

    [Fact]
    public async Task RunIssueAsync_ShouldExtractTokenCountsFromThreadTokenUsageUpdatedPayloads()
    {
        if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return;
        }

        var updates = new List<AgentRunUpdate>();
        var runner = CreateRunner();
        using var harness = CreateAppServerHarness(ThreadTokenUsageUpdatedScript());

        var result = await runner.RunIssueAsync(
            CreateRequest("id-9", "#9", harness.WorkspacePath, harness.Command, 30_000),
            (update, _) =>
            {
                updates.Add(update);
                return Task.CompletedTask;
            });

        Assert.True(result.Success, result.Stderr);

        var tokenUpdate = Assert.Single(updates, update =>
            update.InputTokens == 11 &&
            update.OutputTokens == 7 &&
            update.TotalTokens == 18);

        Assert.Equal("thread/tokenUsage/updated", tokenUpdate.EventType);
        Assert.Equal(11, tokenUpdate.InputTokens);
        Assert.Equal(7, tokenUpdate.OutputTokens);
        Assert.Equal(18, tokenUpdate.TotalTokens);
        Assert.Contains(updates, update => update.EventType == "turn_completed");
    }

    [Fact]
    public void CodexProtocolValueNormalizer_ShouldNormalizeSandboxValuesForCurrentAppServerProtocol()
    {
        Assert.Equal("danger-full-access", CodexProtocolValueNormalizer.NormalizeThreadSandbox("dangerFullAccess"));
        Assert.Equal("workspace-write", CodexProtocolValueNormalizer.NormalizeThreadSandbox("workspaceWrite"));
        Assert.Equal("dangerFullAccess", CodexProtocolValueNormalizer.GetTurnSandboxPolicyType("danger-full-access"));
        Assert.Equal("readOnly", CodexProtocolValueNormalizer.GetTurnSandboxPolicyType("read-only"));
    }

    private static CodexAgentRunner CreateRunner(ITrackerClient? trackerClient = null)
    {
        return new CodexAgentRunner([trackerClient ?? new SequencedTrackerClient([])], NullLogger<CodexAgentRunner>.Instance);
    }

    private static AgentRunRequest CreateRequest(
        string issueId,
        string issueIdentifier,
        string workspacePath,
        string command,
        int timeoutMs,
        int maxTurns = 1,
        TrackerQuery? trackerQuery = null,
        string threadSandbox = "danger-full-access",
        string turnSandboxPolicy = "danger-full-access")
    {
        return new AgentRunRequest(
            IssueId: issueId,
            IssueIdentifier: issueIdentifier,
            IssueTitle: $"Issue {issueIdentifier}",
            WorkspacePath: workspacePath,
            Prompt: "test prompt",
            Command: command,
            TimeoutMs: timeoutMs,
            MaxTurns: maxTurns,
            ApprovalPolicy: "never",
            ThreadSandbox: threadSandbox,
            TurnSandboxPolicy: turnSandboxPolicy,
            // Windows CI can take more than five seconds to cold-start the PowerShell fake app-server.
            ReadTimeoutMs: AppServerHarnessReadTimeoutMs,
            TrackerQuery: trackerQuery);
    }

    private static TrackerQuery CreateTrackerQuery()
    {
        return new TrackerQuery(
            Endpoint: "https://api.github.com/graphql",
            ApiKey: "test-token",
            Owner: "released",
            Repo: "symphony",
            ActiveStates: ["Open"],
            Labels: [],
            Milestone: null);
    }

    private static string EchoCommand() => "echo symphony-runner-ok";

    private static string SleepCommand()
    {
        return RuntimeInformation.IsOSPlatform(OSPlatform.Windows)
            ? "ping 127.0.0.1 -n 6 > nul"
            : "sleep 5";
    }

    private static string LargeOutputCommand() => "for /L %i in (1,1,40000) do @echo 0123456789";

    private static AppServerHarness CreateAppServerHarness(string script)
    {
        var workspacePath = Directory.CreateDirectory(Path.Combine(Path.GetTempPath(), $"{Guid.NewGuid():N}-runner")).FullName;
        var scriptPath = Path.Combine(workspacePath, "fake-app-server.ps1");
        var wrapperPath = Path.Combine(workspacePath, "fake-app-server-wrapper.cmd");
        File.WriteAllText(scriptPath, script);
        File.WriteAllText(wrapperPath, "@echo off\r\npowershell -NoProfile -ExecutionPolicy Bypass -File \"%~1\"\r\n");
        return new AppServerHarness(workspacePath, $"call \"{wrapperPath}\" \"{scriptPath}\"");
    }

    private static int CountOccurrences(string value, string needle)
    {
        var count = 0;
        var index = 0;
        while ((index = value.IndexOf(needle, index, StringComparison.OrdinalIgnoreCase)) >= 0)
        {
            count++;
            index += needle.Length;
        }

        return count;
    }

    private static string StandardCompletionScript() => """
        $turnIndex = 0
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                $turnIndex++
                @{ id = $request.id; result = @{ turn = @{ id = "turn-$turnIndex" } } } | ConvertTo-Json -Compress
                @{ method = 'turn/completed'; params = @{ message = "turn-$turnIndex done"; usage = @{ input_tokens = $turnIndex; output_tokens = $turnIndex; total_tokens = ($turnIndex * 2) } } } | ConvertTo-Json -Compress
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string PaginatedModelFallbackScript() => """
        $threadStarts = 0
        $catalogPages = 0
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{} } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'model/list') {
                $catalogPages++
                if ($catalogPages -eq 1 -and -not $request.params.cursor) {
                    @{ id = $request.id; result = @{ data = @(@{ id = 'gpt-5.5'; isDefault = $false; hidden = $false }); nextCursor = 'page-2' } } | ConvertTo-Json -Depth 8 -Compress
                    continue
                }
                if ($catalogPages -eq 2 -and $request.params.cursor -eq 'page-2') {
                    @{ id = $request.id; result = @{ data = @(@{ id = 'gpt-6-astra'; isDefault = $true; hidden = $false }); nextCursor = $null } } | ConvertTo-Json -Depth 8 -Compress
                    continue
                }
                throw 'unexpected model catalog request'
            }
            if ($request.method -eq 'thread/start') {
                $threadStarts++
                if ($threadStarts -eq 1 -and -not $request.params.model) {
                    @{ id = $request.id; result = @{ model = 'gpt-6-sol'; thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Depth 8 -Compress
                    continue
                }
                if ($threadStarts -eq 2 -and $request.params.model -eq 'gpt-6-astra') {
                    @{ id = $request.id; result = @{ model = 'gpt-6-astra'; thread = @{ id = 'thread-2' } } } | ConvertTo-Json -Depth 8 -Compress
                    continue
                }
                throw 'unexpected thread model'
            }
            if ($request.method -eq 'turn/start') {
                if ($catalogPages -ne 2 -or $threadStarts -ne 2 -or $request.params.threadId -ne 'thread-2') { throw 'fallback was not used' }
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ method = 'turn/completed'; params = @{ turn = @{ id = 'turn-1'; status = 'completed' } } } | ConvertTo-Json -Depth 8 -Compress
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{} } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string FailedCompletionScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{} } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ method = 'turn/completed'; params = @{ turn = @{ id = 'turn-1'; status = 'failed'; error = @{ message = 'model unavailable' } } } } | ConvertTo-Json -Compress -Depth 8
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string ApprovalAndToolScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ id = 'approval-1'; method = 'approval/request'; params = @{ kind = 'command' } } | ConvertTo-Json -Compress
                $approval = ([Console]::In.ReadLine() | ConvertFrom-Json)
                if (-not $approval.result.approved) { throw 'approval not granted' }
                @{ id = 'tool-1'; method = 'item/tool/call'; params = @{ name = 'github_graphql'; input = @{ query = 'query { viewer { login } }' } } } | ConvertTo-Json -Compress
                $tool = ([Console]::In.ReadLine() | ConvertFrom-Json)
                if (-not $tool.result.success) { throw 'tool call failed' }
                @{ method = 'notification'; params = @{ message = 'working'; usage = @{ input_tokens = 10; output_tokens = 4; total_tokens = 14 }; rate_limits = @{ remaining = 42 } } } | ConvertTo-Json -Compress
                @{ method = 'turn/completed'; params = @{ message = 'done' } } | ConvertTo-Json -Compress
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string UserInputScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ id = 'input-1'; method = 'item/tool/requestUserInput'; params = @{ prompt = 'Need input' } } | ConvertTo-Json -Compress
                Start-Sleep -Milliseconds 500
            }
        }
        """;

    private static string PartialLineCompletionScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                $payload = (@{ method = 'turn/completed'; params = @{ message = 'partial-line' } } | ConvertTo-Json -Compress)
                [Console]::Out.Write($payload.Substring(0, 12))
                [Console]::Out.Flush()
                Start-Sleep -Milliseconds 100
                [Console]::Out.WriteLine($payload.Substring(12))
                [Console]::Out.Flush()
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string ThreadTokenUsageUpdatedScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ method = 'thread/tokenUsage/updated'; params = @{ threadId = 'thread-1'; turnId = 'turn-1'; tokenUsage = @{ total = @{ inputTokens = 11; cachedInputTokens = 3; outputTokens = 7; reasoningOutputTokens = 2; totalTokens = 18 }; last = @{ inputTokens = 5; cachedInputTokens = 1; outputTokens = 3; reasoningOutputTokens = 1; totalTokens = 8 }; modelContextWindow = 258400 } } } | ConvertTo-Json -Depth 6 -Compress
                @{ method = 'turn/completed'; params = @{ message = 'done' } } | ConvertTo-Json -Compress
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private static string ToolFailureScript() => """
        while (($line = [Console]::In.ReadLine()) -ne $null) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $request = $line | ConvertFrom-Json
            if ($request.method -eq 'initialize') { @{ id = $request.id; result = @{ serverInfo = @{ name = 'fake'; version = '1.0' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'thread/start') { @{ id = $request.id; result = @{ thread = @{ id = 'thread-1' } } } | ConvertTo-Json -Compress; continue }
            if ($request.method -eq 'turn/start') {
                @{ id = $request.id; result = @{ turn = @{ id = 'turn-1' } } } | ConvertTo-Json -Compress
                @{ id = 'tool-1'; method = 'item/tool/call'; params = @{ name = 'github_graphql'; input = @{ query = 'query { viewer { login } }' } } } | ConvertTo-Json -Compress
                $tool = ([Console]::In.ReadLine() | ConvertFrom-Json)
                if ($tool.result.success) { throw 'tool call unexpectedly succeeded' }
                if ($tool.result.error -ne 'github_graphql_errors') { throw "unexpected error code: $($tool.result.error)" }
                @{ method = 'turn/completed'; params = @{ message = 'tool failed as expected' } } | ConvertTo-Json -Compress
                continue
            }
            if ($request.method -eq 'shutdown') { @{ id = $request.id; result = @{ ok = $true } } | ConvertTo-Json -Compress; break }
        }
        """;

    private sealed class AppServerHarness(string workspacePath, string command) : IDisposable
    {
        public string WorkspacePath { get; } = workspacePath;

        public string Command { get; } = command;

        public void Dispose()
        {
            try
            {
                if (Directory.Exists(WorkspacePath))
                {
                    Directory.Delete(WorkspacePath, recursive: true);
                }
            }
            catch
            {
            }
        }
    }

    private sealed class SequencedTrackerClient(
        IReadOnlyList<string> states,
        GitHubGraphQlExecutionResult? graphQlResult = null,
        IReadOnlyList<bool>? filterResults = null) : IGitHubTrackerClient
    {
        private readonly Queue<string> pendingStates = new(states);
        private readonly GitHubGraphQlExecutionResult configuredGraphQlResult =
            graphQlResult ?? new GitHubGraphQlExecutionResult(true, "{\"data\":{\"viewer\":{\"login\":\"nick\"}}}");

        public int RefreshCount { get; private set; }
        public int GraphQlCalls { get; private set; }

        public Task<IReadOnlyList<NormalizedIssue>> FetchCandidateIssuesAsync(TrackerQuery query, CancellationToken cancellationToken = default)
            => Task.FromResult<IReadOnlyList<NormalizedIssue>>([]);

        public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByStatesAsync(TrackerQuery query, IReadOnlyList<string> states, CancellationToken cancellationToken = default)
            => Task.FromResult<IReadOnlyList<NormalizedIssue>>([]);

        public Task<IReadOnlyList<NormalizedIssue>> FetchIssuesByIdsAsync(TrackerQuery query, IReadOnlyList<string> issueIds, CancellationToken cancellationToken = default)
        {
            RefreshCount++;
            var nextState = pendingStates.Count == 0 ? "Closed" : pendingStates.Dequeue();
            var matchesFilters = filterResults is null || filterResults[RefreshCount - 1];
            return Task.FromResult<IReadOnlyList<NormalizedIssue>>([new NormalizedIssue(issueIds[0], "#1", "Test", null, null, nextState, null, null, null, query.Labels, [], [], null, null, matchesFilters)]);
        }

        public Task<GitHubGraphQlExecutionResult> ExecuteGitHubGraphQlAsync(TrackerQuery query, string graphQlDocument, string? variablesJson, CancellationToken cancellationToken = default)
        {
            GraphQlCalls++;
            return Task.FromResult(configuredGraphQlResult);
        }
    }

    private static AgentRunUpdate CreateProtocolUpdate(string json)
    {
        using var document = JsonDocument.Parse(json);
        var method = typeof(CodexAgentRunner).GetMethod(
            "CreateProtocolUpdate",
            BindingFlags.NonPublic | BindingFlags.Static);
        var eventName = document.RootElement.TryGetProperty("method", out var methodProperty) && methodProperty.ValueKind == JsonValueKind.String
            ? methodProperty.GetString()
            : document.RootElement.TryGetProperty("event", out var eventProperty) && eventProperty.ValueKind == JsonValueKind.String
                ? eventProperty.GetString()
                : document.RootElement.TryGetProperty("type", out var typeProperty) && typeProperty.ValueKind == JsonValueKind.String
                    ? typeProperty.GetString()
                    : "other_message";

        Assert.NotNull(method);
        return Assert.IsType<AgentRunUpdate>(method!.Invoke(null, [document.RootElement, eventName, null, null, null]));
    }
}

internal sealed class RealCodexCliFactAttribute : FactAttribute
{
    public RealCodexCliFactAttribute()
    {
        if (!string.Equals(Environment.GetEnvironmentVariable("SYMPHONY_RUN_REAL_CODEX_TESTS"), "1", StringComparison.Ordinal))
        {
            Skip = "Set SYMPHONY_RUN_REAL_CODEX_TESTS=1 to test the installed Codex CLI and authenticated account.";
        }
    }
}
