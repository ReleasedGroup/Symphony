# Workspace lifecycle cleanup

## Administrator policy

`workspace.cleanup.mode` accepts `retain` (leave workspace and local history),
`terminal` (only confirmed terminal issues), or `ineligible` (default: existing
cleanup of terminal and otherwise ineligible issues). The latter is the most
aggressive safe mode; it never means force-delete or cleanup on successful exit.
`workspace.cleanup.dry_run: true` reports tracker-qualified candidates without
removal hooks, filesystem cleanup, or issue-history purge. Normal reconciliation
still runs. Preview logs do not assert filesystem safety or absence of active owners.
There is no automatic age/size limit. This policy does not change Codex session or
native-agent retention. See [the full reference](WorkflowReference.md).

Both gates are checked again using the current workflow immediately before removal.
Clean detached-HEAD worktrees are preserved; their commits may lack a retained
branch reference. Local unpublished commits on named branches remain in the shared clone.
Disabling cleanup releases a stale cleanup reservation while respecting foreign
leases. All existing filesystem/ownership checks remain mandatory.

Implements SPEC sections 8.4–8.6, 9, 10, 15 and 17. State, label and milestone
changes (including workflow filter edits) make retained work eligible for cleanup.
Running workers are canceled first. Removal takes place during reconciliation after
finalization and worker lease release, rather than using a worker's old workflow
snapshot. Missing tracker data or a failed refresh preserves the workspace.

Cleanup uses the existing durable `cleanup` dispatch claim. It prevents dispatch
of the same issue while removal is in progress, survives failed removal/restarts,
and is released when fresh tracker data confirms eligibility again. Startup scans
open and terminal issues; polling also discovers matching leftover directories
when worktrees remain. Unknown directories are never inferred to be obsolete from
absence in a candidate list. Existing worker and foreign-owner leases remain gates.

Immediately before removal, reconciliation refreshes eligibility again. A remote
change after that final read cannot be made atomic with local filesystem deletion;
a subsequent eligible dispatch recreates the workspace from the retained branch.

Git, hook and agent subprocesses have an owned lifetime. Windows private job objects
terminate contained descendants when the scope ends, including children whose
parent exited. Teardown waits up to ten seconds for job processes to exit. Processes
are assigned immediately after launch; children created before assignment are a
remaining Windows launch race. No process-name scanning or killing external lock
holders is performed. Non-Windows teardown uses the owned process tree.

Each removal attempts up to four times, waiting 200, 400 and 800 milliseconds between
failures. The cross-process clone lock waits at most ten seconds; each cleanup has
a bounded cancellation budget (30 seconds plus at most 60 seconds for its hook).
Persistent failures remain reserved and are retried on subsequent polls. Structured
`workspace_cleanup_retry`, `workspace_cleanup_preserved`, and existing cleanup
failure/deferred logs explain recovery decisions.

Containment is platform-aware. Parent identifiers, overlapping clone/worktree roots,
and symbolic links or junctions in the workspace path or Git registration are refused.
A worktree must reference the configured shared clone. On Unix, a clean checkout may
contain committed symbolic links, including links to directories and missing targets.
Symphony verifies each link's literal text against its Git index entry and lets
`git worktree remove` unlink it. This path requires a named branch and uses neither
a removal hook nor a recursive filesystem fallback. Windows reparse points, ignored
or changed links, and checkouts with links and a configured removal hook are retained.

## Recovering leftover issue work

When a registered issue branch has leftover work, Symphony schedules a Codex cleanup
review. The poller continues serving other issues. Codex sees the current base,
local commits, staged edits, merge conflicts and untracked filenames. It reads the
issue and its previous PRs to determine which changes still belong in the repository.

Codex can finish an open issue PR or publish a follow-up when the previous PR has
closed. It resolves conflicts and uses the configured repository checks before
merging. GitHub must confirm a merge into the configured base. If all the remaining
changes are already integrated, generated or obsolete, Codex records why they can
be discarded. Pending checks and unsuccessful attempts return to the polling cycle.
The worker operates without an approval prompt.

The operational log records `workspace_cleanup_review_started` and the review
outcome, reason and PR number. Symphony stores the decision with the cleanup claim
and a fingerprint of the branch, index and affected files. Before removing the worktree
it checks the tracker, claim, location and fingerprint again. Edits made after
review trigger a fresh assessment. A restart can resume a recorded decision.
Pausing dispatch defers new model turns. A review already in progress counts as
an active worker while the instance drains.

Ignored build output in a link-free checkout remains disposable. A sibling
`.symphony-cleanup` marker records file hashes before deletion so interrupted
filesystem cleanup can distinguish remaining files from later edits. Local branches
stay in the shared clone. Workspace roots must be writable only by trusted workers
and administrators.
