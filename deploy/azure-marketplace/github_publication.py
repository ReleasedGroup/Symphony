"""Publish a repository-bound GitHub action and keep its receipt across retries."""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import struct
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_reconciliation as reconciliation
from docs_draft_broker import GitHub
from workspace_context import github_item
from workspace_policy import MAX_FILE, MAX_PROPOSAL_BYTES, revision

STATE = Path("/var/lib/symphony-publications/actions.sqlite")
SOCKET = "/run/symphony-workspace/publication.sock"
WORKSPACE_SOCKET = "/run/symphony-workspace/broker.sock"
LIMIT = 768 * 1024
FIELDS = {
    "read_issue": {"page"},
    "read_pull_request": {"number", "page"},
    "create_issue": {"title", "body"},
    "edit_issue": {"title", "body", "expectedUpdatedAt"},
    "comment_issue": {"body"},
    "close_issue": {"expectedUpdatedAt"},
    "create_branch": {"baseSha"},
    "publish_pull_request": {"title", "body", "message", "baseSha", "files"},
    "edit_pull_request": {"number", "title", "body", "headSha", "expectedUpdatedAt"},
    "convert_pull_request_to_draft": {"number", "headSha", "expectedUpdatedAt"},
    "comment_pull_request": {"number", "body", "headSha"},
    "update_pull_request": {"number", "message", "headSha", "files"},
    "reconcile_pull_request": {"number", "headSha", "baseSha", "resolutions"},
    "merge_pull_request": {"number", "headSha", "baseSha"},
}
RESUMABLE_MERGES = ("waiting_for_checks", "conflicts", "behind", "draft", "checks_failed")

CLEANUP_WRITES = {"publish_pull_request", "update_pull_request", "reconcile_pull_request", "merge_pull_request"}


def verify_cleanup_grant(grant, workspace, config, tracker_key):
    if not isinstance(grant, str) or not re.fullmatch(r"[0-9]{1,12}\.[0-9a-f]{64}", grant) or not tracker_key:
        raise ValueError("Invalid cleanup session.")
    expiry, signature = grant.split(".")
    payload = "\n".join(("symphony-cleanup-v1", config["githubOwner"] + "/" + config["githubRepo"],
                         config["baseBranch"], workspace, expiry))
    if int(expiry) <= time.time() or not hmac.compare_digest(hmac.digest(tracker_key.encode(), payload.encode(), "sha256").hex(), signature):
        raise ValueError("Cleanup session expired or belongs to a different worktree.")
    return True


class MergeWaiting(ValueError):
    def __init__(self, state):
        self.state = state or "unknown"
        super().__init__(f"GitHub merge state is {self.state}. The reviewed head is not ready to merge.")


class TargetChanged(ValueError):
    pass


class MergeBlocked(ValueError):
    def __init__(self, state, *, dependency=False):
        self.state = state
        self.dependency = dependency
        reasons = {
            "conflicts": "Resolve the conflicting files on this PR branch before merging.",
            "behind": "Bring the current base into this PR branch before merging.",
            "draft": "This PR is a draft. Wait for it to be marked ready for review.",
            "checks_failed": "Read github_check_logs for the failing job, step and output. Compare affected files on the current base and published head with github_pr_source, including paths with no merge conflict. Repair this PR and verify its new head with GitHub checks. Other providers supply links and annotations through github_pull_request.",
        }
        if dependency:
            reasons.update(conflicts="Dependabot's PR conflicts with the current base. Inspect its source and recheck its refreshed head.",
                           behind="Dependabot's PR is behind the base. Recheck its refreshed head against the current base.",
                           checks_failed="Read github_check_logs and github_pr_source for this Dependabot revision. Publish any repository repair on the assigned Symphony branch and recheck the dependency PR.")
        super().__init__(reasons[state])


def check_merge_blocker(draft, state, conflicting, *, dependency=False):
    if draft or state == "draft":
        raise MergeBlocked("draft", dependency=dependency)
    if conflicting or state == "dirty":
        raise MergeBlocked("conflicts", dependency=dependency)
    if state == "behind":
        raise MergeBlocked("behind", dependency=dependency)


class ExistingPullRequest(ValueError):
    def __init__(self, number):
        self.number = number
        super().__init__(f"This issue already has open PR #{number}. Continue that pull request.")


MERGE_CHECKS = """query($repository: ID!, $number: Int!, $threads: Boolean! = false, $after: String) {
  node(id: $repository) { ... on Repository { pullRequest(number: $number) {
    headRefOid baseRef { target { oid } } isDraft mergeable mergeStateStatus reviewDecision
    commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
    reviewThreads(first: 100, after: $after) @include(if: $threads) { nodes { isResolved } pageInfo { hasNextPage endCursor } }
  } } }
}"""


def verify_merge_checks(api, repository_id, details, *, dependency=False):
    variables = {"repository": repository_id, "number": details["number"]}
    if dependency:
        variables["threads"] = True
    cursors = set()
    while True:
        response = api("POST", "/graphql", {"query": MERGE_CHECKS, "variables": dict(variables)})
        repository = (response.get("data") or {}).get("node") or {}
        pr = repository.get("pullRequest")
        if response.get("errors") or not pr:
            raise MergeWaiting("checks_unavailable")
        live_base = ((pr.get("baseRef") or {}).get("target") or {}).get("oid")
        if not live_base or not pr.get("headRefOid"):
            raise MergeWaiting("checks_unavailable")
        if pr["headRefOid"] != details["headSha"] or live_base != details["baseSha"]:
            raise TargetChanged("The reviewed head or base moved during verification.")
        check_merge_blocker(pr.get("isDraft"), (pr.get("mergeStateStatus") or "").lower(),
                            pr.get("mergeable") == "CONFLICTING", dependency=dependency)
        commits = (pr.get("commits") or {}).get("nodes") or []
        commit = commits[0]["commit"] if commits else {}
        if commit.get("oid") != details["headSha"] or "statusCheckRollup" not in commit:
            raise MergeWaiting("checks_unavailable")
        rollup = commit["statusCheckRollup"]
        if dependency and not rollup:
            raise MergeWaiting("checks_unavailable")
        if rollup and rollup.get("state") in {"FAILURE", "ERROR"}:
            raise MergeBlocked("checks_failed", dependency=dependency)
        if rollup is not None and rollup.get("state") != "SUCCESS":
            raise MergeWaiting(rollup.get("state") or "checks_unavailable")
        if pr.get("mergeStateStatus") != "CLEAN" or pr.get("reviewDecision") in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
            raise MergeWaiting(pr.get("reviewDecision") or pr.get("mergeStateStatus"))
        if not dependency:
            return
        if pr.get("isDraft") is not False or pr.get("mergeable") != "MERGEABLE":
            raise MergeWaiting("mergeability_unavailable")
        if "reviewDecision" not in pr or pr["reviewDecision"] not in {None, "APPROVED"}:
            raise MergeWaiting("reviews_unavailable")
        threads = pr.get("reviewThreads") or {}
        page = threads.get("pageInfo") or {}
        nodes = threads.get("nodes")
        if (not isinstance(nodes, list) or type(page.get("hasNextPage")) is not bool
                or any(not isinstance(t, dict) or type(t.get("isResolved")) is not bool for t in nodes)):
            raise MergeWaiting("reviews_unavailable")
        if any(not t["isResolved"] for t in nodes):
            raise MergeWaiting("unresolved_review_threads")
        if not page["hasNextPage"]:
            return
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise MergeWaiting("reviews_unavailable")
        cursors.add(cursor)
        variables["after"] = cursor


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def text_value(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
        raise ValueError("Text is empty or exceeds the action limit.")


def validate(action, details, trusted=()):
    required = FIELDS.get(action)
    optional = {"draft"} if action == "publish_pull_request" else set()
    if required is None or not isinstance(details, dict) or not required <= details.keys() <= required | optional:
        raise ValueError("Supply the required fields and only supported options for this GitHub action.")
    if "draft" in details and type(details["draft"]) is not bool:
        raise ValueError("The draft option must be a boolean.")
    for key in ("baseSha", "headSha"):
        if key in details and (
            not isinstance(details[key], str) or not re.fullmatch(r"[0-9a-f]{40}", details[key])
        ):
            raise ValueError("Supply the complete reviewed Git commit SHA.")
    for key in ("number", "page"):
        if key in details and (type(details[key]) is not int or not 1 <= details[key] <= 2_147_483_647):
            raise ValueError("Invalid GitHub number or page.")
    for key, limit in (("title", 256), ("body", 16384), ("message", 1024), ("expectedUpdatedAt", 64)):
        if key in details:
            text_value(details[key], limit)
    if action == "create_issue" and any(reconciliation.dependency_assignment(details[field]) is not None
                                        for field in ("title", "body")):
        raise reconciliation.DependencyAssignmentDenied("A repository maintainer must create the dependency-merge assignment in GitHub.")
    if "resolutions" in details:
        reconciliation.validate_resolutions(details["resolutions"], trusted)
    if "files" in details:
        files = details["files"]
        if not isinstance(files, list) or not 1 <= len(files) <= 32:
            raise ValueError("Submit one to 32 individually reviewable file changes.")
        paths = set()
        for entry in files:
            if not isinstance(entry, dict) or set(entry) not in ({"path", "text"}, {"path", "base64"}, {"path", "worktreeSha256"}):
                raise ValueError("Each change requires a relative path and text, base64 or worktreeSha256.")
            path = entry["path"]
            reconciliation.require_trusted_workflow(path, trusted)
            if not reconciliation.editable_path(path, trusted) or path in paths:
                raise ValueError("Invalid, duplicate or protected publication path.")
            if "worktreeSha256" in entry:
                if not isinstance(entry["worktreeSha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["worktreeSha256"]):
                    raise ValueError("Supply the complete worktree SHA-256 revision.")
            elif "base64" in entry:
                if not isinstance(entry["base64"], str) or len(base64.b64decode(entry["base64"], validate=True)) > 262144:
                    raise ValueError("Binary file exceeds 256 KiB or contains invalid base64.")
            elif entry["text"] is not None and (not isinstance(entry["text"], str) or len(entry["text"].encode()) > 262144):
                raise ValueError("File text exceeds 256 KiB.")
            paths.add(path)
    if len(canonical(details).encode()) > LIMIT // 2:
        raise ValueError("Publication proposal is too large.")


def fetch_worktree_blob(workspace, path, fingerprint):
    request = {"action": "publication_blob", "workspace": workspace, "path": path, "worktreeSha256": fingerprint}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        connection.connect(WORKSPACE_SOCKET)
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as stream:
            header = json.loads(stream.readline(4096))
            if "error" in header:
                raise ValueError(header["error"])
            size = header.get("size")
            if type(size) is not int or not 0 <= size <= MAX_FILE:
                raise ValueError("Invalid publication file length from the workspace broker.")
            content = stream.read(size)
            if len(content) != size:
                raise ValueError("The workspace file transfer was incomplete.")
            return content


def worktree_refs(details):
    return [entry for entry in details.get("files", []) if "worktreeSha256" in entry]


def verified_blobs(details, read):
    blobs = {}
    total = 0
    for entry in worktree_refs(details):
        fingerprint = entry["worktreeSha256"]
        content = read(entry["path"], fingerprint)
        if not isinstance(content, bytes) or len(content) > MAX_FILE or revision(content) != fingerprint:
            raise ValueError("The publication file does not match its worktree SHA-256 revision.")
        total += len(content)
        if total > MAX_PROPOSAL_BYTES:
            raise ValueError("Worktree files in a proposal exceed 16 MiB.")
        blobs[fingerprint] = content
    return blobs


def stored_blobs(db, identifier):
    return dict(db.execute("SELECT sha256,content FROM worktree_blobs WHERE proposal=?", (identifier,)))


def export_proposal(db, proposal):
    blobs = stored_blobs(db, proposal["id"])
    if blobs:
        proposal["worktreeBlobs"] = {sha: base64.b64encode(data).decode() for sha, data in blobs.items()}
    return proposal


def external_blobs(exported):
    details = exported["manifest"]["details"]
    encoded = exported.get("worktreeBlobs", {})
    wanted = {entry["worktreeSha256"] for entry in worktree_refs(details)}
    if not isinstance(encoded, dict) or set(encoded) != wanted:
        raise ValueError("The external publication is missing or contains unexpected worktree files.")

    def decode(_path, sha):
        value = encoded[sha]
        if not isinstance(value, str) or len(value) > 4 * ((MAX_FILE + 2) // 3):
            raise ValueError("Invalid external publication file length.")
        return base64.b64decode(value, validate=True)
    return verified_blobs(details, decode)


def db_open(path=STATE):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS proposals(
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, request_key TEXT NOT NULL,
        digest TEXT NOT NULL, manifest TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT, repository_id TEXT,
        UNIQUE(workspace, request_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS repository_bindings(
        generation TEXT NOT NULL, repository TEXT NOT NULL, node_id TEXT NOT NULL,
        PRIMARY KEY(generation, repository))""")
    db.execute("""CREATE TABLE IF NOT EXISTS worktree_blobs(
        proposal TEXT NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY(proposal, sha256))""")
    return db


def view(row, full=False):
    result = {"id": row["id"], "digest": row["digest"], "state": row["state"]}
    if full:
        result["manifest"] = json.loads(row["manifest"])
        result["repositoryId"] = row["repository_id"]
    if row["receipt"]:
        recorded = json.loads(row["receipt"])
        if row["state"] == "existing_pull_request":
            result.update(existingPullRequest=recorded["number"], nextTool="github_pull_request")
        elif row["state"] in RESUMABLE_MERGES:
            result.update(recorded)
        elif row["state"] == "applied":
            result["receipt"] = recorded
    return result


def lookup(db, identifier, workspace=None):
    row = db.execute("SELECT * FROM proposals WHERE id=?", (identifier,)).fetchone()
    if row is None or (workspace is not None and row["workspace"] != workspace):
        raise ValueError("Unknown action for this worktree.")
    return row


def issue_actions(db, scope, action, states):
    placeholders = ",".join("?" for _ in states)
    return db.execute(f"""SELECT id, digest, state, json_extract(receipt,'$.number') AS published_number,
           json_extract(manifest,'$.details.number') AS target_number, json_extract(manifest,'$.details.headSha') AS head_sha,
           json_extract(manifest,'$.details.baseSha') AS base_sha, json_extract(manifest,'$.expires') AS expires
           FROM proposals WHERE workspace=? AND json_extract(manifest,'$.repository')=? COLLATE NOCASE
           AND json_extract(manifest,'$.generation')=? AND json_extract(manifest,'$.base')=?
           AND json_extract(manifest,'$.action')=? AND state IN ({placeholders}) ORDER BY rowid DESC""",
        (str(scope["issue"]), scope["repository"], scope["generation"], scope["base"], action, *states)).fetchall()


def existing_proposal(db, workspace, key, scope):
    old = db.execute("SELECT * FROM proposals WHERE workspace=? AND request_key=?", (workspace, key)).fetchone()
    if old and any(json.loads(old["manifest"]).get(k) != v for k, v in scope.items()):
        raise ValueError("Request key already describes a different action.")
    return view(old) if old else None


def propose(db, workspace, key, action, details, config, generation, *, blob_reader=fetch_worktree_blob):
    if not isinstance(workspace, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", workspace):
        raise ValueError("Publication requires an assigned numbered GitHub issue worktree.")
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", key):
        raise ValueError("Use a unique request key of eight to 64 letters, digits, hyphens or underscores.")
    scope = {
        "repository": config["githubOwner"] + "/" + config["githubRepo"],
        "base": config["baseBranch"],
        "generation": generation,
        "issue": int(workspace),
        "action": action,
        "details": details,
    }
    old = existing_proposal(db, workspace, key, scope)
    if old:
        return old
    validate(action, details, reconciliation.trusted_workflow_paths(config))
    # Capture the reviewed bytes before taking a SQLite write lock or making a GitHub mutation.
    blobs = verified_blobs(details, lambda path, sha: blob_reader(workspace, path, sha))
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = existing_proposal(db, workspace, key, scope)
        if old:
            return old
        db.execute("""DELETE FROM worktree_blobs WHERE proposal IN (
            SELECT p.id FROM proposals p JOIN worktree_blobs b ON b.proposal=p.id
            WHERE p.state IN ('stale','existing_pull_request','applied') OR json_extract(p.manifest,'$.expires')<=?)""", (now,))
        if blobs:
            size = db.execute("SELECT coalesce(sum(length(content)),0) FROM worktree_blobs").fetchone()[0]
            if size + sum(map(len, blobs.values())) > 256 * 1024 * 1024:
                raise ValueError("The instance has reached its 256 MiB pending publication file budget.")
        count = db.execute(
            "SELECT count(*) FROM proposals WHERE workspace=? AND state IN ('pending','approved','requested','waiting_for_checks') AND json_extract(manifest,'$.expires')>?",
            (workspace, now),
        ).fetchone()[0]
        if count >= 32:
            raise ValueError("This worktree has 32 outstanding review requests.")
        manifest = {**scope, "id": secrets.token_hex(16), "created": now, "expires": now + 7200}
        db.execute(
            "INSERT INTO proposals(id,workspace,request_key,digest,manifest,state) VALUES(?,?,?,?,?,'pending')",
            (manifest["id"], workspace, key, digest(manifest), canonical(manifest)),
        )
        db.executemany("INSERT INTO worktree_blobs VALUES(?,?,?)",
                       ((manifest["id"], sha, content) for sha, content in blobs.items()))
        return view(lookup(db, manifest["id"]))


def transition(db, identifier, fingerprint, expected, desired, workspace=None, repository_id=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = lookup(db, identifier, workspace)
        manifest = json.loads(row["manifest"])
        if row["digest"] != fingerprint or digest(manifest) != fingerprint:
            raise ValueError("Review digest does not match the stored action.")
        if row["state"] != expected or int(time.time()) >= manifest["expires"]:
            raise ValueError("Action is expired or has not reached the required approval state.")
        if desired in {"applying", "requested"} and manifest["action"] in {"publish_pull_request", "merge_pull_request", "reconcile_pull_request"}:
            for active in issue_actions(db, manifest, manifest["action"], ("applying", "requested")):
                if active["id"] != identifier and active["target_number"] == manifest["details"].get("number"):
                    raise ValueError("Another publication for this issue and target is in progress. Resume the existing work.")
        db.execute(
            "UPDATE proposals SET state=?,repository_id=coalesce(repository_id,?) WHERE id=?",
            (desired, repository_id, identifier),
        )
        return view(lookup(db, identifier), True)


def complete(db, identifier, fingerprint, receipt):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = lookup(db, identifier)
        manifest = json.loads(row["manifest"])
        if (
            row["digest"] != fingerprint
            or not isinstance(receipt, dict)
            or receipt.get("id") != identifier
            or receipt.get("digest") != fingerprint
            or receipt.get("action") != manifest["action"]
            or receipt.get("repository") != manifest["repository"]
            or len(canonical(receipt).encode()) > LIMIT
        ):
            raise ValueError("Receipt does not match the claimed action.")
        if row["state"] == "applied" and row["receipt"] == canonical(receipt):
            return view(row)
        if row["state"] != "applying":
            raise ValueError("This action is not awaiting a receipt.")
        action = manifest["action"]
        if action == "publish_pull_request" and "draft" in manifest["details"] and receipt.get("draft") is not manifest["details"]["draft"]:
            raise ValueError("The receipt does not confirm the requested draft state.")
        if action == "convert_pull_request_to_draft" and (receipt.get("draft") is not True or receipt.get("headSha") != manifest["details"]["headSha"]):
            raise ValueError("The receipt does not confirm draft conversion at the reviewed head.")
        if action in {"merge_pull_request", "reconcile_pull_request", "update_pull_request", "convert_pull_request_to_draft"}:
            if (receipt.get("number") != manifest["details"]["number"] or not reconciliation.SHA.fullmatch(receipt.get("headSha") or "")
                    or (action == "merge_pull_request" and receipt["headSha"] != manifest["details"]["headSha"])
                    or (action == "reconcile_pull_request" and receipt.get("baseSha") != manifest["details"]["baseSha"])):
                raise ValueError("The receipt belongs to a different PR revision.")
        db.execute(
            "UPDATE proposals SET state='applied', receipt=? WHERE id=?", (canonical(receipt), identifier)
        )
        db.execute("DELETE FROM worktree_blobs WHERE proposal=?", (identifier,))
        if action in {"merge_pull_request", "reconcile_pull_request", "update_pull_request"}:
            for previous in issue_actions(db, manifest, "merge_pull_request", RESUMABLE_MERGES):
                superseded = previous["head_sha"] == manifest["details"]["headSha"] and previous["head_sha"] != receipt["headSha"]
                if previous["target_number"] == receipt["number"] and (action == "merge_pull_request" or superseded):
                    db.execute("UPDATE proposals SET state='stale',receipt=NULL WHERE id=?", (previous["id"],))
        return view(lookup(db, identifier))


class MissingWorkflowScope(ValueError):
    """GitHub reported a missing scope before the publisher attempted a write."""


def require_workflow_scope(repository, token):
    # Fine-grained and installation tokens use repository permissions. GitHub enforces
    # those at the write endpoint. Classic tokens advertise their actual OAuth scopes.
    if not isinstance(token, str) or not (token.startswith(("ghp_", "gho_")) or re.fullmatch(r"[0-9a-f]{40}", token)):
        return
    request = Request("https://api.github.com/repos/" + repository, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "Symphony-publisher",
    })
    try:
        with GitHub(token).opener.open(request, timeout=10) as response:
            scopes = response.headers.get("X-OAuth-Scopes")
    except HTTPError as exc:
        raise ValueError(f"GitHub could not verify the workflow credential (HTTP {exc.code}).") from None
    if scopes is not None and "workflow" not in {scope.strip() for scope in scopes.split(",")}:
        raise MissingWorkflowScope("GitHub reports that the configured token lacks the workflow scope. "
                                   "Enable workflow on the setup PAT or configured publication token, then retry this request.")


def verify_merge_workflows(api, repository, base, pr, details, token, trusted):
    head_sha, base_sha = details["headSha"], details["baseSha"]
    try:
        comparison = api("GET", f"/repos/{repository}/compare/{base_sha}...{head_sha}?per_page=1")
        changes = comparison.get("files")
    except ValueError:
        # The API also limits response bytes when many files have large patches.
        changes = None
    # GitHub returns at most 300 files. Verify an incomplete comparison with Git
    # at the same revisions, including both sides of every rename.
    if not isinstance(changes, list) or len(changes) >= 300 or len(changes) != pr.get("changed_files", len(changes)):
        with reconciliation.open_plan(repository, pr["head"]["ref"], base, head_sha, base_sha, token, inspect_merge=False) as plan:
            names = plan.git("diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", f"{base_sha}...{head_sha}",
                             "--", ":(icase).github/workflows").stdout
            paths = [name.decode("utf-8", errors="backslashreplace") for name in names.split(b"\0")[:-1]]
    else:
        paths = []
        for change in changes:
            for key in (("previous_filename", "filename") if change.get("status") == "renamed" else ("filename",)):
                name = change.get(key)
                if not isinstance(name, str) or not name:
                    raise ValueError("GitHub returned an incomplete changed path for the reviewed revisions.")
                paths.append(name)
    for path in paths:
        reconciliation.require_trusted_workflow(path, trusted)
    if any(path in trusted for path in paths):
        require_workflow_scope(repository, token)


def execute(api, manifest, fingerprint, repository, repository_id, base, check_api=None, *,
            git_token=None, before_push=None, trusted=(), cleanup=False, blobs=None):
    if (
        digest(manifest) != fingerprint
        or manifest["repository"] != repository
        or manifest["base"] != base
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not re.fullmatch(r"[0-9a-f]{32}", manifest["id"])
        or int(time.time()) >= manifest["expires"]
    ):
        raise ValueError("Reviewed action scope or expiration does not match.")
    action, d = manifest["action"], manifest["details"]
    validate(action, d, trusted)
    verified = verified_blobs(d, lambda _path, sha: (blobs or {}).get(sha))
    root = "/repos/" + repository
    meta = api("GET", root)
    if meta["node_id"] != repository_id or meta["full_name"].casefold() != repository.casefold():
        raise ValueError("GitHub repository identity changed.")
    if any(row["path"] in trusted for row in d.get("files", d.get("resolutions", []))):
        require_workflow_scope(repository, git_token)
    issue = manifest["issue"]
    prefix = f"symphony/issue-{issue}-"
    branch = prefix + manifest["id"]
    marker = f"\n\n<!-- Symphony reviewed action {manifest['id']} -->"
    receipt = {"id": manifest["id"], "digest": fingerprint, "repository": repository, "action": action}

    def read_ref(name):
        return api("GET", root + "/git/ref/heads/" + quote(name, safe="/"))["object"]["sha"]

    def verify_base():
        if read_ref(base) != d["baseSha"]:
            raise TargetChanged("The reviewed base branch moved.")

    def reviewed_pr():
        item = api("GET", root + f"/pulls/{d['number']}")
        try:
            if action == "merge_pull_request" and not cleanup:
                reconciliation.assigned_pr_branch(api, repository, item, repository_id, base, issue, d["number"], d["headSha"])
            else:
                reconciliation.owned_branch(item, repository_id, base, issue, d["headSha"])
        except reconciliation.DependencyAssignmentDenied:
            raise
        except ValueError as exc:
            raise TargetChanged(str(exc)) from exc
        return item

    def make_commit(parent):
        tree = api("GET", root + "/git/commits/" + parent)["tree"]["sha"]
        directories = {}

        def file_mode(path, deleting):
            current = tree
            parts = path.split("/")
            for index, part in enumerate(parts):
                if current not in directories:
                    listing = api("GET", root + "/git/trees/" + current)
                    if listing.get("truncated"):
                        raise ValueError("The target Git directory listing is incomplete.")
                    directories[current] = {entry["path"]: entry for entry in listing["tree"]}
                entry = directories[current].get(part)
                if entry is None:
                    if deleting:
                        raise ValueError("The file selected for deletion does not exist at the reviewed revision.")
                    return "100644"
                if index == len(parts) - 1 and entry["mode"] in {"100644", "100755"}:
                    return entry["mode"]
                if index == len(parts) - 1 or entry["type"] != "tree":
                    raise ValueError("Publication can only update regular files inside Git directories.")
                current = entry["sha"]
            raise ValueError("Invalid publication path.")

        entries = []
        for change in d["files"]:
            deleting = "text" in change and change["text"] is None
            entries.append({"path": change["path"], "mode": file_mode(change["path"], deleting), "type": "blob"})
        for entry, change in zip(entries, d["files"]):
            if "worktreeSha256" in change or "base64" in change:
                encoded = change.get("base64")
                if "worktreeSha256" in change:
                    encoded = base64.b64encode(verified[change["worktreeSha256"]]).decode()
                entry["sha"] = api("POST", root + "/git/blobs", {"content": encoded, "encoding": "base64"})["sha"]
            elif change["text"] is None:
                entry["sha"] = None
            else:
                entry["content"] = change["text"]
        new_tree = api("POST", root + "/git/trees", {"base_tree": tree, "tree": entries})["sha"]
        return api(
            "POST", root + "/git/commits", {"message": d["message"], "tree": new_tree, "parents": [parent]}
        )["sha"]

    if action in {"read_issue", "read_pull_request"}:
        number = issue if action == "read_issue" else d["number"]
        kind = "github_issue" if action == "read_issue" else "github_pull_request"
        item = github_item(lambda path: api("GET", root + path), kind, number, d["page"])
        if len(canonical(item).encode()) > LIMIT // 2:
            raise ValueError("GitHub context exceeds the receipt size limit.")
        return {**receipt, "number": number, "url": item["html_url"], "item": item}
    if action == "create_issue":
        result = api("POST", root + "/issues", {"title": d["title"], "body": d["body"] + marker})
    elif action in {"edit_issue", "comment_issue", "close_issue"}:
        path = root + f"/issues/{issue}"
        item = api("GET", path)
        if "pull_request" in item or item["state"] != "open" or item["number"] != issue:
            raise ValueError("The assigned issue is no longer open.")
        if action in {"edit_issue", "close_issue"}:
            if item["updated_at"] != d["expectedUpdatedAt"]:
                raise ValueError("The issue changed after review.")
            if action == "edit_issue":
                old_scope = reconciliation.dependency_assignment(item.get("title"), item.get("body"))
                new_scope = reconciliation.dependency_assignment(d["title"], d["body"])
                if (new_scope is not None and old_scope != "all"
                        and (new_scope == "all" or not new_scope.issubset(old_scope or ()))):
                    raise reconciliation.DependencyAssignmentDenied("Workers cannot give an issue additional Dependabot merge authority.")
            changes = (
                {"state": "closed"} if action == "close_issue" else {"title": d["title"], "body": d["body"]}
            )
            result = api("PATCH", path, changes)
        else:
            result = api("POST", path + "/comments", {"body": d["body"] + marker})
    elif action in {"create_branch", "publish_pull_request"}:
        verify_base()
        sha = make_commit(d["baseSha"]) if action == "publish_pull_request" else d["baseSha"]
        verify_base()
        ref = api("POST", root + "/git/refs", {"ref": "refs/heads/" + branch, "sha": sha})
        if ref["object"]["sha"] != sha or read_ref(branch) != sha:
            raise ValueError("Unexpected branch receipt.")
        receipt.update(branch=branch, headSha=sha)
        if action == "create_branch":
            return receipt
        verify_base()
        result = api(
            "POST",
            root + "/pulls",
            {
                "base": base,
                "head": branch,
                "title": d["title"],
                "body": d["body"] + marker,
                "draft": d.get("draft", False),
                "maintainer_can_modify": False,
            },
        )
        if result["head"]["sha"] != sha or result["base"]["ref"] != base or result.get("draft") is not d.get("draft", False):
            raise ValueError("Unexpected pull request revision or draft state in the GitHub receipt.")
        receipt["draft"] = result["draft"]
    else:
        pr = reviewed_pr()
        path = root + f"/pulls/{d['number']}"
        if action == "convert_pull_request_to_draft":
            if pr.get("number") != d["number"] or type(pr.get("draft")) is not bool or not pr.get("node_id"):
                raise ValueError("GitHub returned an unexpected pull request.")
            if not pr["draft"]:
                if pr.get("updated_at") != d["expectedUpdatedAt"]:
                    raise TargetChanged("The pull request changed after review. Read its latest review state.")
                reply = api("POST", "/graphql", {
                    "query": """mutation($id: ID!) {
                      convertPullRequestToDraft(input: {pullRequestId: $id}) {
                        pullRequest { id number state isDraft headRefOid }
                      }
                    }""",
                    "variables": {"id": pr["node_id"]},
                })
                converted = ((reply.get("data") or {}).get("convertPullRequestToDraft") or {}).get("pullRequest") or {}
                if (reply.get("errors") or converted.get("id") != pr["node_id"] or converted.get("number") != d["number"]
                        or converted.get("state") != "OPEN" or converted.get("headRefOid") != d["headSha"] or converted.get("isDraft") is not True):
                    raise ValueError("GitHub did not confirm draft conversion for the reviewed pull request.")
            return {**receipt, "number": d["number"], "headSha": d["headSha"], "draft": True, "url": pr["html_url"]}
        if action == "edit_pull_request":
            if pr["updated_at"] != d["expectedUpdatedAt"]:
                raise ValueError("The pull request changed after review.")
            result = api("PATCH", path, {"title": d["title"], "body": d["body"]})
        elif action == "comment_pull_request":
            result = api("POST", root + f"/issues/{d['number']}/comments", {"body": d["body"] + marker})
        elif action == "update_pull_request":
            sha = make_commit(d["headSha"])
            reviewed_pr()
            api(
                "PATCH",
                root + "/git/refs/heads/" + quote(pr["head"]["ref"], safe="/"),
                {"sha": sha, "force": False},
            )
            return {**receipt, "number": d["number"], "headSha": sha, "url": pr["html_url"]}
        elif action == "reconcile_pull_request":
            verify_base()
            branch = pr["head"]["ref"]
            with reconciliation.open_plan(repository, branch, base, d["headSha"], d["baseSha"], git_token, trusted=trusted) as plan:
                sha = plan.resolve(d["resolutions"], d["number"], base, manifest["created"])
                repaired = {**receipt, "number": d["number"], "headSha": sha, "baseSha": d["baseSha"], "url": pr["html_url"]}
                reviewed_pr()
                verify_base()
                if sha != d["headSha"]:
                    if before_push:
                        before_push(repaired)
                    plan.push(branch, sha)
                return repaired
        elif action == "merge_pull_request":
            verify_base()
            dependency = reconciliation.dependabot_pr(pr)
            check_merge_blocker(pr["draft"], pr.get("mergeable_state"), pr.get("mergeable") is False, dependency=dependency)
            if check_api is not None or dependency:
                verify_merge_checks(check_api or api, repository_id, d, dependency=dependency)
            if pr.get("mergeable") is not True or pr.get("mergeable_state") != "clean":
                raise MergeWaiting(pr.get("mergeable_state"))
            verify_merge_workflows(api, repository, base, pr, d, git_token, trusted)
            method = next(
                (
                    name
                    for name, setting in (
                        ("squash", "allow_squash_merge"),
                        ("merge", "allow_merge_commit"),
                        ("rebase", "allow_rebase_merge"),
                    )
                    if meta.get(setting)
                ),
                None,
            )
            if method is None:
                raise ValueError("The repository has no enabled merge method.")
            if check_api is not None or dependency:
                verify_base()
            result = api("PUT", path + "/merge", {"sha": d["headSha"], "merge_method": method})
            if result.get("merged") is not True:
                raise ValueError("GitHub declined the merge.")
            return {
                **receipt,
                "number": d["number"],
                "headSha": d["headSha"],
                "mergeSha": result["sha"],
                "url": pr["html_url"],
            }
        else:
            raise ValueError("Unsupported publication.")
    return {
        **receipt,
        "number": result.get("number", issue if action == "comment_issue" else d.get("number")),
        "url": result["html_url"],
        "updatedAt": result.get("updated_at"),
    }


def bind_repository(db, api, manifest):
    scope = manifest["generation"], manifest["repository"]
    query = "SELECT node_id FROM repository_bindings WHERE generation=? AND repository=?"
    bound = db.execute(query, scope).fetchone()
    if bound:
        return bound["node_id"]
    repo = api("GET", "/repos/" + manifest["repository"])
    if (repo["full_name"].casefold() != manifest["repository"].casefold()
            or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", repo["node_id"])):
        raise ValueError("GitHub returned an unexpected repository identity.")
    with db:
        db.execute("INSERT OR IGNORE INTO repository_bindings VALUES(?,?,?)", (*scope, repo["node_id"]))
    return db.execute(query, scope).fetchone()["node_id"]


def recover_reconciliation(db, row, manifest, config, api):
    if (manifest["repository"] != config["githubOwner"] + "/" + config["githubRepo"] or manifest["base"] != config["baseBranch"]
            or digest(manifest) != row["digest"]):
        raise ValueError("The stored reconciliation scope changed.")
    root = "/repos/" + manifest["repository"]
    if api("GET", root)["node_id"] != row["repository_id"]:
        raise TargetChanged("GitHub repository identity changed.")
    details = manifest["details"]
    pr = api("GET", root + f"/pulls/{details['number']}")
    head = (pr.get("head") or {}).get("sha")
    try:
        reconciliation.owned_branch(pr, row["repository_id"], manifest["base"], manifest["issue"], head, allow_closed=True)
    except ValueError:
        head = None  # A deleted fork or retargeted PR cannot confirm the original write.
    candidate = json.loads(row["receipt"]) if row["receipt"] else None
    if candidate and candidate["headSha"] == head:
        return complete(db, row["id"], row["digest"], candidate)
    if head != details["headSha"] or pr["state"] != "open" or manifest["expires"] <= int(time.time()):
        with db:
            db.execute("UPDATE proposals SET state='stale',receipt=NULL WHERE id=? AND state='applying'", (row["id"],))
        return view(lookup(db, row["id"]))
    # The original parent is still current. A retry can only push the original deterministic commit.
    return None


def execute_approved(db, identifier, fingerprint, workspace, config, writer, api_factory=GitHub, *, automatic=False, cleanup=False):
    desired = "applying" if writer else "requested"
    row = lookup(db, identifier, workspace)
    if row["digest"] != fingerprint:
        raise ValueError("Digest does not match the stored action.")
    manifest = json.loads(row["manifest"])
    if cleanup and manifest["action"] not in CLEANUP_WRITES | {"read_issue", "read_pull_request"}:
        raise ValueError("Cleanup sessions can only maintain the assigned issue’s pull request.")
    recovering = row["state"] == "applying" and manifest["action"] in {"reconcile_pull_request", "convert_pull_request_to_draft"} and writer
    if not recovering and row["state"] in {"requested", "applying", "applied", "existing_pull_request", "stale"}:
        return view(row)
    expected = "pending" if automatic else "approved"
    if recovering or (automatic and manifest["action"] == "merge_pull_request" and row["state"] in RESUMABLE_MERGES):
        expected = row["state"]
    if row["state"] != expected:
        raise ValueError("Action has not reached the required publication state.")
    if automatic and not writer:
        raise ValueError("The installed GitHub publication credential is unavailable.")
    trusted = reconciliation.trusted_workflow_paths(config)
    api = api_factory(writer) if writer else None
    if recovering and manifest["action"] == "reconcile_pull_request":
        recovered = recover_reconciliation(db, row, manifest, config, api)
        if recovered is not None:
            return recovered
    validate(manifest["action"], manifest["details"], trusted)
    repository_id = bind_repository(db, api, manifest) if automatic else None
    try:
        claimed = transition(db, identifier, fingerprint, expected, desired, workspace, repository_id)
    except ValueError:
        row = lookup(db, identifier, workspace)
        if row["digest"] == fingerprint and row["state"] in {"requested", "applying", "applied"}:
            return view(row)
        raise
    if not writer:
        return view(lookup(db, identifier))
    attempted_write = False

    def send(method, *args):
        nonlocal attempted_write
        if method != "GET":
            attempted_write = True
        return api(method, *args)

    def record_candidate(receipt):
        nonlocal attempted_write
        with db:
            saved = canonical(receipt)
            changed = db.execute("""UPDATE proposals SET receipt=? WHERE id=? AND state='applying'
                AND (receipt IS NULL OR receipt=?)""", (saved, identifier, saved))
            if changed.rowcount != 1:
                raise ValueError("The recorded reconciliation changed. Recover its receipt before continuing.")
        attempted_write = True

    try:
        if automatic and manifest["action"] not in {"read_issue", "read_pull_request"}:
            issue = api("GET", f"/repos/{manifest['repository']}/issues/{manifest['issue']}")
            allowed_states = {"open", "closed"} if cleanup else {"open"}
            if issue.get("number") != manifest["issue"] or issue.get("state") not in allowed_states or "pull_request" in issue:
                raise TargetChanged("The assigned GitHub issue is no longer open.")
        if manifest["action"] == "publish_pull_request":
            for previous in issue_actions(db, manifest, "publish_pull_request", ("applied",)):
                number = previous["published_number"]
                if type(number) is not int or number <= 0:
                    raise ValueError("The previous publication has no verified pull request number.")
                pr = api("GET", f"/repos/{manifest['repository']}/pulls/{number}")
                if pr["state"] == "open":
                    expected_branch = f"symphony/issue-{manifest['issue']}-{previous['id']}"
                    if (pr.get("number") != number or pr["base"]["repo"]["node_id"] != claimed["repositoryId"]
                            or (pr["head"].get("repo") or {}).get("node_id") != claimed["repositoryId"]
                            or pr["head"]["ref"] != expected_branch):
                        raise TargetChanged(f"Previously published PR #{number} changed repository or source branch.")
                    raise ExistingPullRequest(number)
        # The GraphQL check query is read-only. Only GitHub mutations and Git pushes can have an uncertain outcome.
        receipt = execute(send, manifest, fingerprint, config["githubOwner"] + "/" + config["githubRepo"],
                          claimed["repositoryId"], config["baseBranch"], check_api=api,
                          git_token=writer, before_push=record_candidate, trusted=trusted, cleanup=cleanup,
                          blobs=stored_blobs(db, identifier))
    except Exception as exc:
        if isinstance(exc, reconciliation.RefRejected):
            recovered = recover_reconciliation(db, lookup(db, identifier), manifest, config, api)
            if recovered is not None:
                return recovered
            with db:
                db.execute("UPDATE proposals SET state=?,receipt=NULL WHERE id=? AND state='applying'",
                           ("pending" if automatic else "approved", identifier))
            raise
        # A GitHub precondition (including pending checks) can be retried. A lost
        # response to a mutation must never cause a second publication.
        if not attempted_write:
            if isinstance(exc, ExistingPullRequest):
                with db:
                    db.execute("UPDATE proposals SET state='existing_pull_request',receipt=? WHERE id=? AND state='applying'",
                               (canonical({"number": exc.number}), identifier))
                return view(lookup(db, identifier))
            state = expected
            if automatic and isinstance(exc, (MergeBlocked, MergeWaiting)):
                state = exc.state if isinstance(exc, MergeBlocked) else "waiting_for_checks"
                details = manifest["details"]
                next_tool = {"waiting_for_checks": "github_resume_work", "conflicts": "github_merge_conflicts",
                             "behind": "github_merge_conflicts", "draft": "github_pull_request", "checks_failed": "github_check_logs"}
                if isinstance(exc, MergeBlocked) and exc.dependency and state in {"conflicts", "behind"}:
                    next_tool[state] = "github_pr_source"
                guidance = {**details, "mergeState": exc.state, "reason": str(exc), "nextTool": next_tool[state]}
                if isinstance(exc, MergeBlocked):
                    scope = [manifest[k] for k in ("repository", "generation", "base", "issue")]
                    guidance["statusRequestKey"] = "merge-status-" + digest([*scope, details, state])[:40]
                    comment = db.execute("SELECT state FROM proposals WHERE workspace=? AND request_key=?",
                                         (workspace, guidance["statusRequestKey"])).fetchone()
                    if comment:
                        guidance["statusCommentState"] = comment["state"]
                with db:
                    db.execute("UPDATE proposals SET state=?,receipt=? WHERE id=? AND state='applying'",
                               (state, canonical(guidance), identifier))
                return view(lookup(db, identifier))
            if (expected in RESUMABLE_MERGES or recovering) and isinstance(exc, (TargetChanged, reconciliation.DependencyAssignmentDenied)):
                state = "stale"
            with db:
                db.execute("UPDATE proposals SET state=? WHERE id=? AND state='applying'", (state, identifier))
        raise
    return complete(db, identifier, fingerprint, receipt)


def submit(db, workspace, args, config, generation, writer, api_factory=GitHub, *, cleanup=False):
    if cleanup and args["operation"] not in CLEANUP_WRITES | {"read_issue", "read_pull_request"}:
        raise ValueError("Unsupported GitHub action for cleanup.")
    proposal = propose(db, workspace, args["requestKey"], args["operation"], args["details"], config, generation)
    if config.get("githubPublicationMode") != "vm":
        return proposal
    return execute_approved(db, proposal["id"], proposal["digest"], workspace, config, writer, api_factory,
                            automatic=True, cleanup=cleanup)


def resume_work(db, workspace, config, generation, writer, api_factory=GitHub, *, cleanup=False, number=None):
    if not isinstance(workspace, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", workspace):
        raise ValueError("Resume work from an assigned numbered GitHub issue worktree.")
    if number is not None and (type(number) is not int or not 1 <= number <= 2_147_483_647):
        raise ValueError("Supply a positive pull request number to resume.")
    scope = {"issue": workspace, "repository": config["githubOwner"] + "/" + config["githubRepo"],
             "generation": generation, "base": config["baseBranch"]}
    published = issue_actions(db, scope, "publish_pull_request", ("applied",))
    result = {"publishedPullRequests": [row["published_number"] for row in published if row["published_number"]]}
    if config.get("githubPublicationMode") != "vm":
        return result
    repairs = [r for r in issue_actions(db, scope, "reconcile_pull_request", ("applying",))
               if number is None or r["target_number"] == number]
    if repairs:
        result["reconciliation"] = execute_approved(db, repairs[0]["id"], repairs[0]["digest"], workspace,
                                                    config, writer, api_factory, automatic=True, cleanup=cleanup)
    waiting = [r for r in issue_actions(db, scope, "merge_pull_request", RESUMABLE_MERGES)
               if r["expires"] > int(time.time()) and (number is None or r["target_number"] == number)]
    if waiting:
        numbers = {r["target_number"] for r in waiting}
        if len(numbers) != 1:
            return {**result, "merge": {"state": "different_targets", "numbers": sorted(numbers)}}
        if len({(r["head_sha"], r["base_sha"]) for r in waiting}) > 1:
            # Several attempts on one PR may survive a restart or an out-of-band branch update.
            # Only the request whose two revisions are currently on GitHub can authorize a merge.
            number = waiting[0]["target_number"]
            api = api_factory(writer)
            root = "/repos/" + scope["repository"]
            if api("GET", root)["node_id"] != bind_repository(db, api, scope):
                raise TargetChanged("GitHub repository identity changed.")
            pr = api("GET", root + f"/pulls/{number}")
            head = (pr.get("head") or {}).get("sha")
            current_base = api("GET", root + "/git/ref/heads/" + quote(scope["base"], safe="/"))["object"]["sha"]
            current = []
            with db:
                for row in waiting:
                    if row["head_sha"] == head and row["base_sha"] == current_base:
                        current.append(row)
                    else:
                        db.execute("UPDATE proposals SET state='stale',receipt=NULL WHERE id=? AND state=?", (row["id"], row["state"]))
            if not current:
                return {**result, "merge": {"state": "stale", "number": number, "reason": "The reviewed head or base moved."}}
            waiting = current
        request = waiting[0]
        try:
            result["merge"] = execute_approved(db, request["id"], request["digest"], workspace, config, writer,
                                               api_factory, automatic=True, cleanup=cleanup)
        except (TargetChanged, reconciliation.DependencyAssignmentDenied) as exc:
            result["merge"] = {"state": "stale", "number": request["target_number"], "reason": str(exc)}
    return result


def serve():
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if not uid or uid != os.stat(SOCKET).st_uid:
            raise ValueError("Unauthorized publication client.")
        peer.settimeout(10)
        with peer.makefile("rb") as stream:
            frame = stream.readline(LIMIT + 1)
        if not frame.endswith(b"\n") or len(frame) > LIMIT:
            raise ValueError("Invalid publication frame.")
        req = json.loads(frame)
        if set(req) - {"cleanupGrant"} != {"workspace", "action", "arguments"}:
            raise ValueError("Invalid publication operation.")
        workspace, name, args = req["workspace"], req["action"], req["arguments"]
        creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
        config = reconciliation.publication_config(creds)
        cleanup = "cleanupGrant" in req and verify_cleanup_grant(req["cleanupGrant"], workspace, config, (creds / "github").read_text().strip())
        generation = (creds / "generation").read_text().strip()
        db = db_open()
        try:
            if name == "github_publication_actions" and not args:
                return {name: sorted(keys) for name, keys in FIELDS.items()
                        if not cleanup or name in CLEANUP_WRITES | {"read_issue", "read_pull_request"}}
            if name == "github_resume_work" and isinstance(args, dict) and set(args) <= {"number"}:
                return resume_work(db, workspace, config, generation, (creds / "writer").read_text().strip(),
                                   cleanup=cleanup, number=args.get("number"))
            if name == "github_propose" and set(args) == {"requestKey", "operation", "details"}:
                return submit(db, workspace, args, config, generation, (creds / "writer").read_text().strip(), cleanup=cleanup)
            row = lookup(db, args["id"], workspace)
            manifest = json.loads(row["manifest"])
            if (
                manifest["generation"] != generation
                or manifest["base"] != config["baseBranch"]
                or manifest["repository"] != config["githubOwner"] + "/" + config["githubRepo"]
            ):
                raise ValueError("Publication belongs to another deployment.")
            if name == "github_publication_status" and set(args) == {"id"}:
                return view(row)
            if name != "github_execute_approved" or set(args) != {"id", "digest"}:
                raise ValueError("Unsupported publication operation.")
            writer = (creds / "writer").read_text().strip()
            return execute_approved(db, args["id"], args["digest"], workspace, config, writer, cleanup=cleanup)
        finally:
            db.close()


def publish_once(exported, fingerprint, repository, repository_id, base, api, journal, *, trusted=()):
    if (
        exported["state"] != "applying"
        or exported["digest"] != fingerprint
        or exported["repositoryId"] != repository_id
        or digest(exported["manifest"]) != fingerprint
        or exported["manifest"]["repository"] != repository
        or exported["manifest"]["base"] != base
    ):
        raise ValueError("An independently approved and claimed manifest is required.")
    journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(journal, timeout=10)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS attempts(digest TEXT PRIMARY KEY, receipt TEXT)")
        with db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT receipt FROM attempts WHERE digest=?", (fingerprint,)).fetchone()
            if existing:
                if existing[0]:
                    return json.loads(existing[0])
                if exported["manifest"]["action"] != "convert_pull_request_to_draft":
                    raise ValueError(
                        "Publication was already attempted. Reconcile its effect on GitHub before recording a receipt."
                    )
            validate(exported["manifest"]["action"], exported["manifest"]["details"], trusted)
            blobs = external_blobs(exported)
            db.execute("INSERT OR IGNORE INTO attempts VALUES(?,NULL)", (fingerprint,))
        try:
            result = execute(api, exported["manifest"], fingerprint, repository, repository_id, base, check_api=api,
                             git_token=getattr(api, "token", None), trusted=trusted, blobs=blobs)
        except (reconciliation.UntrustedWorkflow, reconciliation.DependencyAssignmentDenied, MissingWorkflowScope):
            # Assignment, path and credential checks precede the remote write. A new grant can retry this digest.
            with db:
                db.execute("DELETE FROM attempts WHERE digest=? AND receipt IS NULL", (fingerprint,))
            raise
        with db:
            db.execute("UPDATE attempts SET receipt=? WHERE digest=?", (canonical(result), fingerprint))
        return result
    finally:
        db.close()


def cli():
    parser = argparse.ArgumentParser(description="Review or apply an exact Symphony GitHub publication.")
    parser.add_argument("command", choices=["review", "approve", "claim", "publish", "record"])
    parser.add_argument("--id")
    parser.add_argument("--confirm", help="SHA-256 digest of the entire reviewed proposal")
    parser.add_argument("--repository-id", help="Expected immutable GitHub repository node ID")
    parser.add_argument("--repository")
    parser.add_argument("--base")
    parser.add_argument("--trusted-workflow-path", action="append", default=[], metavar="PATH",
                        help="Allow one exact GitHub Actions workflow path for external publication. Repeat to allow another path.")
    parser.add_argument(
        "--journal",
        type=Path,
        default=Path.home() / ".local/state/symphony-publications/publisher.sqlite",
        help="Persistent replay journal for this external publisher",
    )
    args = parser.parse_args()
    if args.command == "publish":
        if not all((args.confirm, args.repository, args.repository_id, args.base)):
            raise ValueError("Specify the reviewed digest, repository, immutable ID and base.")
        data = sys.stdin.buffer.read(24 * 1024 * 1024 + 1)
        if len(data) > 24 * 1024 * 1024:
            raise ValueError("External publication exceeds 24 MiB.")
        exported = json.loads(data)
        return publish_once(
            exported,
            args.confirm,
            args.repository,
            args.repository_id,
            args.base,
            GitHub(os.environ["GITHUB_TOKEN"]),
            args.journal,
            trusted=reconciliation.trusted_workflow_paths({"trustedWorkflowPaths": args.trusted_workflow_path}),
        )
    if os.geteuid() != 0:
        raise PermissionError("Only the VM operator can approve, claim or record publications.")
    db = db_open()
    try:
        row = lookup(db, args.id)
        if args.command == "review":
            return export_proposal(db, view(row, True))
        if not args.confirm or row["digest"] != args.confirm:
            raise ValueError("The complete reviewed digest is required.")
        if args.command == "approve":
            if not args.repository_id or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", args.repository_id):
                raise ValueError("Supply the expected immutable GitHub repository node ID.")
            return transition(
                db, args.id, args.confirm, "pending", "approved", repository_id=args.repository_id
            )
        if args.command == "claim":
            return export_proposal(db, transition(db, args.id, args.confirm, "requested", "applying"))
        return complete(db, args.id, args.confirm, json.load(sys.stdin))
    finally:
        db.close()


if __name__ == "__main__":
    try:
        output = serve() if sys.argv[1:] == ["--socket"] else cli()
        print(json.dumps({"result": output} if sys.argv[1:] == ["--socket"] else output), flush=True)
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error) as exc:
        print(
            json.dumps(
                {"error": str(exc) if isinstance(exc, ValueError) else "Publication service unavailable."}
            ),
            flush=True,
        )
        sys.exit(1)
