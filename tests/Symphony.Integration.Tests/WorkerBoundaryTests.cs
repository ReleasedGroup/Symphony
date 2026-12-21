using Symphony.Core.Models;

namespace Symphony.Integration.Tests;

public sealed partial class CodexAgentRunnerTests
{
    [Fact]
    [Trait("Spec", "17.5")]
    public async Task CompletedShellWithoutAReaderKeepsItsExitStatus()
    {
        using var harness = new AppServerHarness(Directory.CreateTempSubdirectory("symphony-shell-").FullName, EchoCommand());
        var request = CreateRequest("opaque", "#1", harness.WorkspacePath, harness.Command, 10000)
            with { Prompt = new string('x', 128 * 1024) };
        var result = await CreateRunner().RunIssueAsync(request, async (update, token) =>
        {
            if (update.EventType == "process_started") await Task.Delay(200, token);
        });
        Assert.True(result.Success);
        Assert.Contains("symphony-runner-ok", result.Stdout);
    }

    [Theory]
    [InlineData("active", null)]
    [InlineData("silent", "turn_timeout")]
    [InlineData("startup", "response_timeout")]
    [InlineData("cancel", "cancel")]
    [InlineData("cancel-failure", "cancel")]
    [Trait("Spec", "17.5")]
    public async Task AppServerDeadlineMeasuresStdoutSilence(string mode, string? expected)
    {
        var root = Directory.CreateTempSubdirectory("symphony-idle-").FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        using var harness = new AppServerHarness(root, $"{python} -u app-server.py {mode}");
        await File.WriteAllTextAsync(Path.Combine(root, "app-server.py"), """
            import json, sys, time
            mode = sys.argv[1]
            def send(obj):
                print(json.dumps(obj), flush=True)
            for line in sys.stdin:
                req = json.loads(line)
                method = req["method"]
                if method == "initialize":
                    if mode == "startup":
                        time.sleep(10)
                    send({"id": req["id"], "result": {}})
                elif method == "thread/start":
                    send({"id": req["id"], "result": {"thread": {"id": "t"}}})
                elif method == "turn/start":
                    send({"id": req["id"], "result": {"turn": {"id": "1"}}})
                    if mode == "cancel-failure":
                        send({"method":"turn/failed","params":{}})
                        break
                    send({"method":"progress","params":{}})
                    for n in range(10):
                        time.sleep(.15)
                        if mode == "active":
                            send({"method":"progress","params":{}})
                        else:
                            print("diagnostic", file=sys.stderr, flush=True)
                    send({"method":"turn/completed","params":{}})
                elif method == "shutdown":
                    send({"id":req["id"], "result":{}})
                    break
            """);
        using var cancellation = new CancellationTokenSource();
        var request = CreateRequest("opaque", "#1", root, harness.Command, 850) with
        { ReadTimeoutMs = mode == "startup" ? 500 : 15000 };
        var run = CreateRunner().RunIssueAsync(request, (update, _) =>
        {
            if (mode == "cancel" && update.EventType == "session_started") cancellation.CancelAfter(100);
            // Force the caller to cancel while a worker failure is being reported.
            if (mode == "cancel-failure" && update.EventType == "turn_failed") cancellation.Cancel();
            return Task.CompletedTask;
        }, cancellation.Token);
        if (expected == "cancel")
        {
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => run);
            Assert.True(cancellation.IsCancellationRequested);
            return;
        }
        var result = await run;
        Assert.Equal(expected, result.ErrorCode);
        Assert.Equal(expected is null, result.Success);
        if (mode == "active") Assert.True(result.Duration.TotalMilliseconds > request.TimeoutMs);
        if (mode == "silent") Assert.Contains("no app-server stdout", result.Stderr);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    [Trait("Spec", "17.5")]
    public async Task WorkersStripAliasesAndCustomReferencesWithoutChangingHost(bool appServer)
    {
        var root = Directory.CreateTempSubdirectory("symphony-env-").FullName;
        var python = OperatingSystem.IsWindows() ? "python" : "python3";
        var file = appServer ? "app-server.py" : "shell.py";
        using var harness = new AppServerHarness(root, $"{python} -u {file}");
        await File.WriteAllTextAsync(Path.Combine(root, file), """
            import json, os, sys
            for key in ["GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "SYNTHETIC_TRACKER_SECRET"]:
                assert key not in os.environ
            assert os.environ["SYNTHETIC_RUNTIME"] == "ok"
            print("fixture-secret-sentinel", file=sys.stderr)
            if "app-server" in sys.argv[0]:
                for line in sys.stdin:
                    req = json.loads(line)
                    method = req["method"]
                    if "id" in req:
                        print(json.dumps({"id": req["id"], "result": {"thread":{"id":"t"}, "turn":{"id":"1"}}}), flush=True)
                    if method == "turn/start":
                        print(json.dumps({"method":"turn/completed","params":{}}), flush=True)
                    if method == "shutdown":
                        break
            """);
        var alias = OperatingSystem.IsWindows() ? "Gh_Enterprise_Token" : "GH_ENTERPRISE_TOKEN";
        const string custom = "SYNTHETIC_TRACKER_SECRET";
        const string runtime = "SYNTHETIC_RUNTIME";
        var original = new[] { alias, custom, runtime }.ToDictionary(name => name, Environment.GetEnvironmentVariable);
        try
        {
            Environment.SetEnvironmentVariable(alias, "synthetic-alias");
            Environment.SetEnvironmentVariable(custom, "fixture-secret-sentinel");
            Environment.SetEnvironmentVariable(runtime, "ok");
            var query = CreateTrackerQuery() with { ApiKey = "fixture-secret-sentinel", SecretEnvironmentNames = [custom] };
            var result = await CreateRunner().RunIssueAsync(CreateRequest("opaque", "#1", root, harness.Command, 10000, trackerQuery: query));
            Assert.True(result.Success);
            Assert.DoesNotContain("fixture-secret-sentinel", result.Stderr);
            Assert.Equal("synthetic-alias", Environment.GetEnvironmentVariable(alias));
            Assert.Equal("fixture-secret-sentinel", Environment.GetEnvironmentVariable(custom));
        }
        finally
        {
            foreach (var (key, value) in original) Environment.SetEnvironmentVariable(key, value);
        }
    }
}
