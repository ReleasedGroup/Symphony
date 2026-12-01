using Microsoft.Extensions.Logging.Abstractions;
using Symphony.Core.Models;
using Symphony.Infrastructure.Workspaces;

namespace Symphony.Integration.Tests;

public sealed partial class WorkspaceManagerTests
{
    [Theory]
    [InlineData("reused")]
    [InlineData("reattached")]
    [InlineData("ahead")]
    [InlineData("local-edits")]
    [InlineData("tracked-collision")]
    [InlineData("untracked-collision")]
    [InlineData("ignored-collision")]
    [InlineData("diverged")]
    [InlineData("detached")]
    [InlineData("wrong-branch")]
    [InlineData("merge-in-progress")]
    [Trait("Spec", "9.2")]
    [Trait("Spec", "9.3")]
    [Trait("Spec", "17.2")]
    public async Task Retry_ShouldBringMergedBaseIntoAssignedWorktreeAndPreserveIssueWork(string scenario)
    {
        var root = Directory.CreateTempSubdirectory("symphony-retry-base-").FullName;
        try
        {
            var origin = Path.Combine(root, "origin");
            var clone = Path.Combine(root, "clone");
            const string baseBranch = "release/current";
            await RunGitAsync(root, ["init", "-b", baseBranch, origin]);
            await RunGitAsync(origin, ["config", "user.name", "Symphony tests"]);
            await RunGitAsync(origin, ["config", "user.email", "tests@example.com"]);
            await File.WriteAllTextAsync(Path.Combine(origin, ".gitignore"), "/ignored.cs\n");
            await File.WriteAllTextAsync(Path.Combine(origin, "guide.md"), "initial guide");
            await RunGitAsync(origin, ["add", "."]);
            await RunGitAsync(origin, ["commit", "-m", "Initial base"]);
            var request = new WorkspacePreparationRequest("I1", "#36", null, root, clone,
                Path.Combine(root, "trees"), baseBranch, origin);
            var manager = new GitWorktreeWorkspaceManager(new NoOpWorkspaceHookRunner(),
                NullLogger<GitWorktreeWorkspaceManager>.Instance);
            var first = await manager.PrepareIssueWorkspaceAsync(request);
            var tree = first.WorkspacePath;
            var baseFile = scenario switch
            {
                "tracked-collision" => "guide.md",
                "ignored-collision" => "ignored.cs",
                _ => "dependency.cs"
            };
            var upstreamPath = Path.Combine(tree, baseFile);
            var guide = Path.Combine(tree, "guide.md");
            var notes = Path.Combine(tree, "notes.txt");

            switch (scenario)
            {
                case "local-edits":
                    await File.WriteAllTextAsync(guide, "staged issue edit");
                    await RunGitAsync(tree, ["add", "guide.md"]);
                    await File.AppendAllTextAsync(guide, " and unstaged edit");
                    await File.WriteAllTextAsync(notes, "issue notes");
                    break;
                case "tracked-collision":
                case "untracked-collision":
                case "ignored-collision":
                    await File.WriteAllTextAsync(upstreamPath, "local content");
                    break;
                case "ahead":
                case "diverged":
                    await File.WriteAllTextAsync(notes, "committed issue work");
                    await RunGitAsync(tree, ["add", "notes.txt"]);
                    await RunGitAsync(tree, ["-c", "user.name=Symphony tests", "-c", "user.email=tests@example.com",
                        "commit", "-m", "Issue change"]);
                    break;
                case "detached":
                    await RunGitAsync(tree, ["switch", "--detach"]);
                    break;
                case "wrong-branch":
                    await RunGitAsync(tree, ["switch", "-c", "other-issue"]);
                    break;
                case "merge-in-progress":
                    var gitDir = (await RunGitAsync(tree, ["rev-parse", "--absolute-git-dir"])).Stdout.Trim();
                    var mergeHead = (await RunGitAsync(tree, ["rev-parse", "HEAD"])).Stdout;
                    await File.WriteAllTextAsync(Path.Combine(gitDir, "MERGE_HEAD"), mergeHead);
                    break;
            }

            var oldHead = (await RunGitAsync(tree, ["rev-parse", "HEAD"])).Stdout;
            var oldStatus = (await RunGitAsync(tree, ["status", "--porcelain"])).Stdout;
            if (scenario == "reattached")
                await RunGitAsync(clone, ["worktree", "remove", tree]);
            if (scenario != "ahead")
            {
                await File.WriteAllTextAsync(Path.Combine(origin, baseFile), "merged dependency");
                await RunGitAsync(origin, ["add", "-f", baseFile]);
                await RunGitAsync(origin, ["commit", "-m", "Merge dependency into configured base"]);
            }
            var baseHead = (await RunGitAsync(origin, ["rev-parse", "HEAD"])).Stdout;

            var retry = await manager.PrepareIssueWorkspaceAsync(request);
            Assert.Equal(scenario == "reattached", retry.CreatedNow);
            Assert.Equal(tree, retry.WorkspacePath);
            Assert.Equal(baseHead, (await RunGitAsync(clone, ["rev-parse", "refs/symphony/origin/" + baseBranch])).Stdout);
            var shouldAdvance = scenario is "reused" or "reattached" or "local-edits";
            Assert.Equal(shouldAdvance || scenario == "ahead", Assert.IsType<WorkspaceBaseRefreshResult>(retry.BaseRefresh).Succeeded);
            Assert.Equal(shouldAdvance ? baseHead : oldHead, (await RunGitAsync(tree, ["rev-parse", "HEAD"])).Stdout);
            Assert.Equal(oldStatus, (await RunGitAsync(tree, ["status", "--porcelain"])).Stdout);
            if (shouldAdvance)
            {
                Assert.Equal("merged dependency", await File.ReadAllTextAsync(upstreamPath));
                Assert.False((await manager.PrepareIssueWorkspaceAsync(request)).CreatedNow);
                Assert.Equal(baseHead, (await RunGitAsync(tree, ["rev-parse", "HEAD"])).Stdout);
            }
            if (scenario == "local-edits")
            {
                Assert.Equal("staged issue edit", (await RunGitAsync(tree, ["show", ":guide.md"])).Stdout);
                Assert.Equal("staged issue edit and unstaged edit", await File.ReadAllTextAsync(guide));
                Assert.Equal("issue notes", await File.ReadAllTextAsync(notes));
            }
            if (scenario.EndsWith("-collision", StringComparison.Ordinal))
            {
                Assert.Equal("local content", await File.ReadAllTextAsync(upstreamPath));
                Assert.Contains(baseFile, retry.BaseRefresh!.Message);
            }
            if (scenario is "diverged" or "ahead")
                Assert.Equal("committed issue work", await File.ReadAllTextAsync(notes));
        }
        finally { TryDeleteDirectory(root); }
    }

    [Fact]
    [Trait("Spec", "17.2")]
    public async Task ExplicitRefresh_ShouldRequireTheLiveAssignmentAndRejectAnotherWorktreesGitMetadata()
    {
        var root = Directory.CreateTempSubdirectory("symphony-refresh-assignment-").FullName;
        try
        {
            var origin = Path.Combine(root, "origin");
            await RunGitAsync(root, ["init", "-b", "main", origin]);
            await RunGitAsync(origin, ["-c", "user.name=Symphony tests", "-c", "user.email=tests@example.com",
                "commit", "--allow-empty", "-m", "Initial"]);
            var manager = new GitWorktreeWorkspaceManager(new NoOpWorkspaceHookRunner(),
                NullLogger<GitWorktreeWorkspaceManager>.Instance);
            var request = new WorkspacePreparationRequest("I1", "#1", null, root, Path.Combine(root, "repo"),
                Path.Combine(root, "trees"), "main", origin);
            await Assert.ThrowsAsync<InvalidOperationException>(() =>
                manager.PrepareIssueWorkspaceAsync(request with { RequireExisting = true }));
            Assert.False(Directory.Exists(Path.Combine(request.WorktreesRoot, "1")));

            var assigned = await manager.PrepareIssueWorkspaceAsync(request);
            var sibling = await manager.PrepareIssueWorkspaceAsync(request with { IssueId = "I2", IssueIdentifier = "#2" });
            var siblingHead = (await RunGitAsync(sibling.WorkspacePath, ["rev-parse", "HEAD"])).Stdout;
            File.Copy(Path.Combine(sibling.WorkspacePath, ".git"), Path.Combine(assigned.WorkspacePath, ".git"), overwrite: true);
            await RunGitAsync(origin, ["-c", "user.name=Symphony tests", "-c", "user.email=tests@example.com",
                "commit", "--allow-empty", "-m", "Advance main"]);
            await Assert.ThrowsAsync<InvalidOperationException>(() =>
                manager.PrepareIssueWorkspaceAsync(request with { RequireExisting = true }));
            Assert.Equal(siblingHead, (await RunGitAsync(sibling.WorkspacePath, ["rev-parse", "HEAD"])).Stdout);
        }
        finally { TryDeleteDirectory(root); }
    }
}
