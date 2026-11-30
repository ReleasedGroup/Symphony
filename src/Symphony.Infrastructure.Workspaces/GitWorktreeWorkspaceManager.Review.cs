using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Symphony.Core.Models;

namespace Symphony.Infrastructure.Workspaces;

public sealed partial class GitWorktreeWorkspaceManager
{
    private async Task<RemovalInspection> InspectReviewableChangesAsync(string path, string branch, string baseBranch,
        string status, bool hasLinks, WorkspaceCleanupRequest request, CancellationToken token)
    {
        var baseRef = GetBaseBranchSnapshotRef(baseBranch);
        if (request.InspectOnly)
            await EnsureLatestFromOriginAsync(path, baseBranch, token);
        var baseCommit = await RunGitAsync(path, ["rev-parse", "--verify", baseRef + "^{commit}"], token, false);
        if (baseCommit.ExitCode != 0)
        {
            // Older shared clones may only have the remote-tracking branch.
            baseCommit = await RunGitAsync(path, ["rev-parse", "--verify", $"refs/remotes/origin/{baseBranch}^{{commit}}"], token, false);
            if (baseCommit.ExitCode != 0)
            {
                await EnsureLatestFromOriginAsync(path, baseBranch, token);
                baseCommit = await RunGitAsync(path, ["rev-parse", "--verify", baseRef + "^{commit}"], token);
            }
        }
        var baseSha = baseCommit.Stdout.Trim();
        var mergeBase = await RunGitAsync(path, ["merge-base", baseSha, "HEAD"], token, false);
        if (mergeBase.ExitCode is not (0 or 1))
            return new RemovalInspection("Git could not read the issue branch history.");
        var ancestor = mergeBase.ExitCode == 0 ? mergeBase.Stdout.Trim() : baseSha;
        var head = (await RunGitAsync(path, ["rev-parse", "HEAD"], token)).Stdout.Trim();
        var dirty = status.Length > 0;
        if (!dirty && head == ancestor)
            return new RemovalInspection(GitOnly: hasLinks);

        var index = (await RunGitAsync(path, ["ls-files", "--stage", "-z"], token)).Stdout;
        var changed = (await RunGitAsync(path, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", "HEAD", "--"], token)).Stdout;
        var untracked = (await RunGitAsync(path, ["ls-files", "--others", "--exclude-standard", "-z"], token)).Stdout;
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        void Include(string value)
        {
            hash.AppendData(Encoding.UTF8.GetBytes(value));
            hash.AppendData([0]);
        }
        foreach (var value in new[] { path, branch, head, baseBranch, index, status, changed, untracked })
            Include(value);
        foreach (var name in (changed + untracked).Split('\0', StringSplitOptions.RemoveEmptyEntries).Distinct(StringComparer.Ordinal))
        {
            var file = Path.Combine(path, name);
            if (Directory.Exists(file))
                return new RemovalInspection("A changed path contains a nested checkout or directory.");
            WorkspacePathSafety.EnsurePathIsWithinRoot(path, file);
            if (File.Exists(file))
            {
                if (!OperatingSystem.IsWindows()) Include(((int)File.GetUnixFileMode(file)).ToString(System.Globalization.CultureInfo.InvariantCulture));
                await using var stream = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.Read);
                Include(Convert.ToHexString(await SHA256.HashDataAsync(stream, token)));
            }
            else Include("absent");
        }
        var fingerprint = Convert.ToHexString(hash.GetHashAndReset());
        if (!request.InspectOnly && fingerprint == request.ReviewedFingerprint)
        {
            if (hasLinks && dirty)
            {
                // Keep Git's non-forced, link-aware removal path. Clear only reviewed changes.
                await RunGitAsync(path, ["restore", "--staged", "--worktree", "--source=HEAD", "--", "."], token);
                foreach (var name in untracked.Split('\0', StringSplitOptions.RemoveEmptyEntries))
                {
                    var file = Path.Combine(path, name);
                    WorkspacePathSafety.EnsurePathIsWithinRoot(path, file);
                    File.Delete(file);
                }
                if ((await RunGitAsync(path, ["status", "--porcelain", "--untracked-files=all"], token)).Stdout.Length != 0 ||
                    !await AreUnchangedGitLinksAsync(path, EnumerateRemovalLinks(path, token).ToArray(), token))
                    return new RemovalInspection("The linked checkout changed after the cleanup review.");
            }
            return new RemovalInspection(GitOnly: hasLinks);
        }

        var reason = dirty ? "The checkout contains uncommitted or conflicted files." : "The issue branch has commits outside its base.";
        var evidence = "";
        if (request.InspectOnly)
        {
            // Index-only edits and local commits are invisible to the Marketplace file MCP.
            // Limit the evidence to Git content in the assigned checkout and exclude worker metadata.
            string[] paths = [".", ":(exclude,icase,glob)**/.codex/**", ":(exclude,icase,glob)**/.agents/**"];
            async Task<string> Patch(params string[] revisions) =>
                (await RunGitAsync(path, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", ..revisions, "--", ..paths], token)).Stdout;
            var committed = (await RunGitAsync(path, ["diff", "--no-renames", "--name-only", "-z", ancestor, head, "--"], token)).Stdout;
            var affected = (committed + changed + untracked).Split('\0', StringSplitOptions.RemoveEmptyEntries).Distinct(StringComparer.Ordinal);
            var baseChanges = new StringBuilder();
            foreach (var batch in affected.Where(name => !name.Split('/').Any(part =>
                         part.Equals(".codex", StringComparison.OrdinalIgnoreCase) || part.Equals(".agents", StringComparison.OrdinalIgnoreCase)))
                     .Chunk(32))
            {
                var diff = await RunGitAsync(path, ["--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                    ancestor, baseSha, "--", ..batch], token);
                baseChanges.Append(diff.Stdout);
            }
            var unmerged = (await RunGitAsync(path, ["ls-files", "--unmerged"], token)).Stdout;
            evidence = JsonSerializer.Serialize(new
            {
                branch, head, baseBranch, baseSha, commonAncestor = mergeBase.ExitCode == 0 ? ancestor : null, status,
                currentBaseChanges = baseChanges.ToString(),
                localCommits = await Patch(ancestor, head),
                stagedChanges = await Patch("--cached", "HEAD"),
                workingChanges = await Patch(),
                unmergedIndex = unmerged,
                conflictSides = unmerged.Length == 0 ? null : new
                {
                    fromAncestor = await Patch("--base"), fromOurs = await Patch("--ours"), fromTheirs = await Patch("--theirs")
                },
                untrackedFiles = untracked.Split('\0', StringSplitOptions.RemoveEmptyEntries)
            });
        }
        return new RemovalInspection(reason, Review: new WorkspaceCleanupReview(fingerprint, evidence, baseBranch));
    }
}
