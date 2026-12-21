using System.Text.Json;
using Microsoft.Extensions.Logging;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Workspaces;

public sealed partial class GitWorktreeWorkspaceManager
{
    private async Task<WorkspaceBaseRefreshResult> RefreshRegisteredWorktreeAsync(
        string sharedClonePath, string worktreePath, string branchName, string snapshotRef,
        string issueIdentifier, CancellationToken cancellationToken)
    {
        WorkspaceBaseRefreshResult Preserve(string reason)
        {
            logger.LogWarning("Workspace base refresh deferred for {IssueIdentifier} on {BranchName}. {Reason}",
                issueIdentifier, branchName, reason);
            return new(false, reason);
        }

        var gitFile = Path.Combine(worktreePath, ".git");
        WorkspacePathSafety.EnsureNoReparsePoints(gitFile);
        if (!File.Exists(gitFile))
            throw new InvalidOperationException("Refusing to reuse an unregistered issue workspace.");

        var gitDirectory = await ReadRegisteredGitDirectoryAsync(sharedClonePath, worktreePath, cancellationToken);
        var branch = await RunGitAsync(worktreePath, ["symbolic-ref", "--quiet", "HEAD"], cancellationToken, false);
        if (branch.ExitCode is not (0 or 1))
            throw new InvalidOperationException("Git could not verify the assigned branch.");
        if (branch.ExitCode == 1 || branch.Stdout.Trim() != $"refs/heads/{branchName}")
            return Preserve("The checkout is detached or belongs to a different branch.");

        string[] operationMarkers = ["MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"];
        if (operationMarkers.Any(name => Path.Exists(Path.Combine(gitDirectory, name))) ||
            (await RunGitAsync(worktreePath, ["ls-files", "--unmerged"], cancellationToken)).Stdout.Length != 0)
            return Preserve("A Git operation or unresolved index is in progress in the issue worktree.");

        var head = (await RunGitAsync(worktreePath, ["rev-parse", "--verify", "HEAD^{commit}"], cancellationToken)).Stdout.Trim();
        var target = (await RunGitAsync(sharedClonePath, ["rev-parse", "--verify", snapshotRef + "^{commit}"], cancellationToken)).Stdout.Trim();
        if (head == target || await IsAncestorAsync(worktreePath, target, head, cancellationToken))
            return new(true, $"The assigned worktree already contains base commit {target}.");

        if (!await IsAncestorAsync(worktreePath, head, target, cancellationToken))
            return Preserve($"The issue branch at {head} and the base at {target} have diverged. Both histories were preserved.");

        // A regular file as hooksPath disables hooks on Windows and Unix. Git checks the index and
        // working tree together, including ignored files that the incoming revision would replace.
        var merge = await RunGitAsync(worktreePath,
            ["-c", $"core.hooksPath={gitFile}", "-c", "submodule.recurse=false", "merge", "--ff-only",
                "--no-autostash", "--no-overwrite-ignore", "--no-stat", target],
            cancellationToken, throwOnNonZeroExitCode: false);
        if (merge.ExitCode != 0)
        {
            if (merge.Stderr.Contains("would be overwritten by merge", StringComparison.Ordinal) ||
                merge.Stderr.Contains("would be removed by merge", StringComparison.Ordinal) ||
                merge.Stderr.Contains("would lose untracked files", StringComparison.Ordinal))
            {
                var paths = merge.Stderr.Split('\n').Where(line => line.StartsWith('\t'))
                    .Take(12).Select(line => line[1..].TrimEnd('\r'));
                return Preserve($"Local files overlap incoming base commit {target}. Git reported {JsonSerializer.Serialize(paths)}.");
            }
            throw new InvalidOperationException($"Git could not fast-forward the assigned worktree (exit {merge.ExitCode}): {merge.Stderr.Trim()}");
        }

        logger.LogInformation("Fast-forwarded {IssueIdentifier} on {BranchName} from {OldRevision} to {BaseRevision}.",
            issueIdentifier, branchName, head, target);
        return new(true, $"Fast-forwarded the assigned worktree from {head} to base commit {target}. Re-read the updated files before continuing.");
    }

    private async Task<bool> IsAncestorAsync(string worktreePath, string ancestor, string descendant, CancellationToken token)
    {
        var result = await RunGitAsync(worktreePath, ["merge-base", "--is-ancestor", ancestor, descendant], token, false);
        return result.ExitCode switch
        {
            0 => true,
            1 => false,
            _ => throw new InvalidOperationException($"Git could not verify issue branch ancestry (exit {result.ExitCode}).")
        };
    }

    private static async Task<string> ReadRegisteredGitDirectoryAsync(string sharedClonePath, string worktreePath, CancellationToken token)
    {
        var gitFile = Path.Combine(worktreePath, ".git");
        WorkspacePathSafety.EnsureNoReparsePoints(gitFile);
        var gitReference = (await File.ReadAllTextAsync(gitFile, token)).Trim();
        if (!gitReference.StartsWith("gitdir: ", StringComparison.Ordinal))
            throw new InvalidOperationException("Workspace does not have a Git worktree reference.");
        var commonDirectory = Path.Combine(sharedClonePath, ".git");
        var gitPath = Path.GetFullPath(gitReference[8..], worktreePath);
        WorkspacePathSafety.EnsurePathIsWithinRoot(Path.Combine(commonDirectory, "worktrees"), gitPath);
        var backpointer = Path.Combine(gitPath, "gitdir");
        var commonPointer = Path.Combine(gitPath, "commondir");
        WorkspacePathSafety.EnsureNoReparsePoints(backpointer);
        WorkspacePathSafety.EnsureNoReparsePoints(commonPointer);
        var registeredGitFile = (await File.ReadAllTextAsync(backpointer, token)).Trim();
        var registeredCommonDir = (await File.ReadAllTextAsync(commonPointer, token)).Trim();
        var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        if (!Path.GetFullPath(registeredGitFile, gitPath).Equals(gitFile, comparison))
            throw new InvalidOperationException("Workspace reference belongs to a different registered worktree.");
        if (!Path.GetFullPath(registeredCommonDir, gitPath).Equals(commonDirectory, comparison))
            throw new InvalidOperationException("Workspace reference belongs to a different shared clone.");
        return gitPath;
    }
}
