using Symphony.Host;
using Symphony.Host.Setup;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Integration.Tests;

public sealed class InstallCommandTests
{
    [Fact]
    public async Task RunAsync_ShouldCreateIsolatedInstanceFilesAndCopyBundlePayload()
    {
        var bundleRoot = CreateTempDirectory("bundle");
        var installRoot = CreateTempDirectory("install");
        var executableName = OperatingSystem.IsWindows() ? "Symphony.exe" : "Symphony";

        try
        {
            Directory.CreateDirectory(Path.Combine(bundleRoot, "wwwroot"));
            Directory.CreateDirectory(Path.Combine(bundleRoot, "data"));
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, executableName), "binary");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.cmd"), "@echo off");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.sh"), "#!/usr/bin/env bash");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "wwwroot", "index.html"), "<html>ok</html>");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "data", "stale.db"), "should-not-copy");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, ".env"), "GITHUB_TOKEN=stale");

            var input = new StringReader($"""
                github_pat_testtoken
                releasedgroup
                symphony
                main
                {installRoot}
                43123
                """);
            var output = new StringWriter();
            var error = new StringWriter();

            var exitCode = await SymphonyInstallCommand.RunAsync(
                new InstallCommandOptions(NoLaunch: true, ShowHelp: false),
                input,
                output,
                error,
                CancellationToken.None,
                CreateRuntime(bundleRoot, executableName, readyToStart: true));

            Assert.Equal(0, exitCode);
            Assert.Equal(string.Empty, error.ToString());

            var workflow = await File.ReadAllTextAsync(Path.Combine(installRoot, "WORKFLOW.md"));
            Assert.Contains("owner: 'releasedgroup'", workflow, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("repo: 'symphony'", workflow, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("base_branch: 'main'", workflow, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("port: 43123", workflow, StringComparison.OrdinalIgnoreCase);

            var marketplace = await RenderMarketplaceWorkflowAsync("""
                {"githubOwner":"releasedgroup","githubRepo":"symphony","baseBranch":"main","labels":["symphony-approved"],
                 "pollSeconds":600,"maxAgents":5,"maxTurns":20,"turnSeconds":3600,"stallSeconds":300}
                """);
            var local = new WorkflowLoader().ParseContent(workflow, "WORKFLOW.md");
            Assert.Equal(local.PromptTemplate, marketplace.PromptTemplate);
            Assert.Contains("Closes #xx", marketplace.PromptTemplate);
            Assert.Contains("30 minutes", marketplace.PromptTemplate);
            Assert.Equal(local.Runtime.Polling, marketplace.Runtime.Polling);
            Assert.Equal(local.Runtime.Agent.MaxConcurrentAgents, marketplace.Runtime.Agent.MaxConcurrentAgents);
            Assert.Equal(local.Runtime.Agent.MaxTurns, marketplace.Runtime.Agent.MaxTurns);
            Assert.Equal(local.Runtime.Tracker.IncludePullRequests, marketplace.Runtime.Tracker.IncludePullRequests);
            Assert.Equal(local.Runtime.Workspace.RemoteUrl, marketplace.Runtime.Workspace.RemoteUrl);
            Assert.Equal(local.Runtime.Hooks, marketplace.Runtime.Hooks);
            Assert.Equal("workspace-write", marketplace.Runtime.Codex.ThreadSandbox);
            Assert.Equal("workspace-write", marketplace.Runtime.Codex.TurnSandboxPolicy);
            Assert.Equal("/var/lib/symphony/workspaces/worktrees", marketplace.Runtime.Workspace.WorktreesRoot);
            Assert.Null(marketplace.Runtime.Server.Port);

            var appSettings = await File.ReadAllTextAsync(Path.Combine(installRoot, "appsettings.json"));
            Assert.Contains("\"InstanceId\"", appSettings, StringComparison.OrdinalIgnoreCase);
            Assert.Contains("symphony.db", appSettings, StringComparison.OrdinalIgnoreCase);

            var environmentFile = await File.ReadAllTextAsync(Path.Combine(installRoot, ".env"));
            Assert.Equal($"GITHUB_TOKEN=github_pat_testtoken{Environment.NewLine}", environmentFile);
            if (!OperatingSystem.IsWindows())
            {
                Assert.Equal(
                    UnixFileMode.UserRead | UnixFileMode.UserWrite,
                    File.GetUnixFileMode(Path.Combine(installRoot, ".env")));
            }

            Assert.True(File.Exists(Path.Combine(installRoot, executableName)));
            Assert.True(File.Exists(Path.Combine(installRoot, "wwwroot", "index.html")));
            Assert.False(File.Exists(Path.Combine(installRoot, "data", "stale.db")));
            Assert.True(File.Exists(Path.Combine(installRoot, OperatingSystem.IsWindows() ? "run-symphony.cmd" : "run-symphony.sh")));
            Assert.Contains("http://127.0.0.1:43123/", output.ToString(), StringComparison.OrdinalIgnoreCase);
        }
        finally
        {
            TryDeleteDirectory(bundleRoot);
            TryDeleteDirectory(installRoot);
        }
    }

    [Fact]
    [Trait("Spec", "17.1")]
    public async Task MarketplaceInstallReadsExistingDeploymentRecordsAndTreatsNewInstructionsAsMarkdown()
    {
        const string fields = """
            "githubOwner":"example","githubRepo":"project","baseBranch":"release/v2","labels":["symphony-approved","Type: Docs"],
            "pollSeconds":45,"maxAgents":2,"turnSeconds":120,"stallSeconds":60
            """;
        var legacy = await RenderMarketplaceWorkflowAsync("{" + fields + "}");
        Assert.Equal(10, legacy.Runtime.Agent.MaxTurns);
        Assert.Equal(45_000, legacy.Runtime.Polling.IntervalMs);
        Assert.Equal("release/v2", legacy.Runtime.Workspace.BaseBranch);

        var custom = await RenderMarketplaceWorkflowAsync("{" + fields + """
            ,"maxTurns":3,"workflowInstructions":"Review {{ issue.title }}.\n---\nKeep $example and 'quoted' text."}
            """);
        Assert.Equal(3, custom.Runtime.Agent.MaxTurns);
        Assert.Equal("Review {{ issue.title }}.\n---\nKeep $example and 'quoted' text.", custom.PromptTemplate);
        Assert.Equal(["symphony-approved", "Type: Docs"], custom.Runtime.Tracker.Labels);
    }

    private static async Task<WorkflowDefinition> RenderMarketplaceWorkflowAsync(string json)
    {
        using var output = new StringWriter();
        using var error = new StringWriter();
        var code = await SymphonyHostApplication.RunCliAsync(["install", "--marketplace-workflow"], error, new StringReader(json), output);
        Assert.True(code == 0, error.ToString());
        return new WorkflowLoader().ParseContent(output.ToString(), "WORKFLOW.md");
    }

    [Fact]
    public async Task RunAsync_ShouldFailFastWhenTokenInputEndsUnexpectedly()
    {
        var bundleRoot = CreateTempDirectory("bundle");
        var executableName = OperatingSystem.IsWindows() ? "Symphony.exe" : "Symphony";

        try
        {
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, executableName), "binary");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.cmd"), "@echo off");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.sh"), "#!/usr/bin/env bash");

            var input = new StringReader(string.Empty);
            var ex = await Assert.ThrowsAsync<SymphonyCliException>(() =>
                SymphonyInstallCommand.RunAsync(
                    new InstallCommandOptions(NoLaunch: true, ShowHelp: false),
                    input,
                    TextWriter.Null,
                    TextWriter.Null,
                    CancellationToken.None,
                    CreateRuntime(bundleRoot, executableName, readyToStart: true)));

            Assert.Contains("GitHub token input ended unexpectedly.", ex.Message, StringComparison.Ordinal);
        }
        finally
        {
            TryDeleteDirectory(bundleRoot);
        }
    }

    [Fact]
    public async Task RunAsync_ShouldFailFastWhenRequiredTextInputEndsUnexpectedly()
    {
        var bundleRoot = CreateTempDirectory("bundle");
        var executableName = OperatingSystem.IsWindows() ? "Symphony.exe" : "Symphony";

        try
        {
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, executableName), "binary");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.cmd"), "@echo off");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.sh"), "#!/usr/bin/env bash");

            var input = new StringReader("github_pat_testtoken");
            var ex = await Assert.ThrowsAsync<SymphonyCliException>(() =>
                SymphonyInstallCommand.RunAsync(
                    new InstallCommandOptions(NoLaunch: true, ShowHelp: false),
                    input,
                    TextWriter.Null,
                    TextWriter.Null,
                    CancellationToken.None,
                    CreateRuntime(bundleRoot, executableName, readyToStart: true)));

            Assert.Contains("GitHub owner input ended unexpectedly.", ex.Message, StringComparison.Ordinal);
        }
        finally
        {
            TryDeleteDirectory(bundleRoot);
        }
    }

    [Theory]
    [InlineData("--help")]
    [InlineData("--HELP")]
    [InlineData("-h")]
    [InlineData("-H")]
    public void InstallCommandOptions_Parse_ShouldAcceptHelpCaseInsensitively(string option)
    {
        var parsed = InstallCommandOptions.Parse([option]);

        Assert.True(parsed.ShowHelp);
    }

    [Fact]
    public async Task RunAsync_ShouldBlockLaunchWhenCodexCliIsNotReady()
    {
        var bundleRoot = CreateTempDirectory("bundle");
        var installRoot = CreateTempDirectory("install");
        var executableName = OperatingSystem.IsWindows() ? "Symphony.exe" : "Symphony";

        try
        {
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, executableName), "binary");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.cmd"), "@echo off");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.sh"), "#!/usr/bin/env bash");

            var input = new StringReader($"""
                github_pat_testtoken
                releasedgroup
                symphony
                main
                {installRoot}
                43123
                n
                """);
            var output = new StringWriter();

            var exitCode = await SymphonyInstallCommand.RunAsync(
                new InstallCommandOptions(NoLaunch: false, ShowHelp: false),
                input,
                output,
                TextWriter.Null,
                CancellationToken.None,
                CreateRuntime(bundleRoot, executableName, readyToStart: false));

            Assert.Equal(0, exitCode);
            Assert.Contains("Codex CLI check:", output.ToString(), StringComparison.Ordinal);
            Assert.Contains("Fix the Codex CLI items above before Symphony starts.", output.ToString(), StringComparison.Ordinal);
            Assert.Contains("Codex is not ready; installation has completed, but Symphony will not be started automatically.", output.ToString(), StringComparison.Ordinal);
        }
        finally
        {
            TryDeleteDirectory(bundleRoot);
            TryDeleteDirectory(installRoot);
        }
    }

    [Fact]
    public async Task RunAsync_ShouldReportCodexCliIssuesForNoLaunchInstalls()
    {
        var bundleRoot = CreateTempDirectory("bundle");
        var installRoot = CreateTempDirectory("install");
        var executableName = OperatingSystem.IsWindows() ? "Symphony.exe" : "Symphony";

        try
        {
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, executableName), "binary");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.cmd"), "@echo off");
            await File.WriteAllTextAsync(Path.Combine(bundleRoot, "setup-symphony.sh"), "#!/usr/bin/env bash");

            var input = new StringReader($"""
                github_pat_testtoken
                releasedgroup
                symphony
                main
                {installRoot}
                43123
                """);
            var output = new StringWriter();

            var exitCode = await SymphonyInstallCommand.RunAsync(
                new InstallCommandOptions(NoLaunch: true, ShowHelp: false),
                input,
                output,
                TextWriter.Null,
                CancellationToken.None,
                CreateRuntime(bundleRoot, executableName, readyToStart: false));

            Assert.Equal(0, exitCode);
            Assert.Contains("Before your first run, fix the Codex CLI items above", output.ToString(), StringComparison.Ordinal);
        }
        finally
        {
            TryDeleteDirectory(bundleRoot);
            TryDeleteDirectory(installRoot);
        }
    }

    private static string CreateTempDirectory(string prefix)
    {
        var path = Path.Combine(Path.GetTempPath(), $"symphony-{prefix}-{Guid.NewGuid():N}");
        Directory.CreateDirectory(path);
        return path;
    }

    private static SymphonyInstallationRuntime CreateRuntime(string bundleRoot, string executableName, bool readyToStart)
    {
        return new SymphonyInstallationRuntime(bundleRoot, executableName, "setup-symphony.cmd", "setup-symphony.sh")
        {
            CodexCliPreflightAsync = _ => Task.FromResult(CreatePreflightResult(readyToStart))
        };
    }

    private static CodexCliPreflightResult CreatePreflightResult(bool readyToStart)
    {
        return readyToStart
            ? new CodexCliPreflightResult(
                InstalledVersion: "0.135.0",
                ValidatedVersion: "0.135.0",
                LatestVersion: "0.135.0",
                LatestVersionSource: "npm",
                LatestVersionVerified: true,
                AuthJsonPath: Path.Combine(Path.GetTempPath(), ".codex", "auth.json"),
                HasAuthJson: true,
                LoginConfigured: true,
                BlockingIssues: [],
                Warnings: [],
                RemediationSteps: [])
            : new CodexCliPreflightResult(
                InstalledVersion: "0.113.0",
                ValidatedVersion: "0.135.0",
                LatestVersion: "0.135.0",
                LatestVersionSource: "npm",
                LatestVersionVerified: true,
                AuthJsonPath: Path.Combine(Path.GetTempPath(), ".codex", "auth.json"),
                HasAuthJson: false,
                LoginConfigured: false,
                BlockingIssues:
                [
                    "Codex CLI 0.113.0 is older than the Symphony-validated version 0.135.0.",
                    $"Codex auth file is missing: '{Path.Combine(Path.GetTempPath(), ".codex", "auth.json")}'."
                ],
                Warnings: [],
                RemediationSteps:
                [
                    "Update Codex CLI with `npm install -g @openai/codex@0.135.0`.",
                    "Run `codex login` in another terminal, finish the sign-in flow, then return here."
                ]);
    }

    private static void TryDeleteDirectory(string path)
    {
        if (!Directory.Exists(path))
        {
            return;
        }

        for (var attempt = 0; attempt < 5; attempt++)
        {
            try
            {
                Directory.Delete(path, recursive: true);
                return;
            }
            catch (IOException) when (attempt < 4)
            {
                Thread.Sleep(100);
            }
            catch (UnauthorizedAccessException) when (attempt < 4)
            {
                Thread.Sleep(100);
            }
        }
    }
}
