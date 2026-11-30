"""Publish a repository-bound GitHub action and keep its receipt across retries."""

import argparse
import hashlib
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
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_draft_broker import GitHub
from workspace_context import github_item

STATE = Path("/var/lib/symphony-publications/actions.sqlite")
SOCKET = "/run/symphony-workspace/publication.sock"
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
    "comment_pull_request": {"number", "body", "headSha"},
    "update_pull_request": {"number", "message", "headSha", "files"},
    "merge_pull_request": {"number", "headSha", "baseSha"},
}


class MergeWaiting(ValueError):
    def __init__(self, state):
        self.state = state or "unknown"
        super().__init__(f"GitHub merge state is {self.state}. The reviewed head is not ready to merge.")


class TargetChanged(ValueError):
    pass


class ExistingPullRequest(ValueError):
    def __init__(self, number):
        self.number = number
        super().__init__(f"This issue already has open PR #{number}. Continue that pull request.")


MERGE_CHECKS = """query($repository: ID!, $number: Int!) {
  node(id: $repository) { ... on Repository { pullRequest(number: $number) {
    headRefOid baseRefOid mergeStateStatus reviewDecision
    commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
  } } }
}"""


def verify_merge_checks(api, repository_id, details):
    response = api("POST", "/graphql", {"query": MERGE_CHECKS,
                   "variables": {"repository": repository_id, "number": details["number"]}})
    repository = (response.get("data") or {}).get("node") or {}
    pr = repository.get("pullRequest")
    if response.get("errors") or not pr:
        raise MergeWaiting("checks_unavailable")
    if pr["headRefOid"] != details["headSha"] or pr["baseRefOid"] != details["baseSha"]:
        raise TargetChanged("The reviewed head or base moved during verification.")
    if pr.get("mergeStateStatus") != "CLEAN" or pr.get("reviewDecision") in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        raise MergeWaiting(pr.get("reviewDecision") or pr.get("mergeStateStatus"))
    commits = (pr.get("commits") or {}).get("nodes") or []
    commit = commits[0]["commit"] if commits else {}
    if commit.get("oid") != details["headSha"] or "statusCheckRollup" not in commit:
        raise MergeWaiting("checks_unavailable")
    rollup = commit["statusCheckRollup"]
    if rollup is not None and rollup.get("state") != "SUCCESS":
        raise MergeWaiting(rollup.get("state") or "checks_unavailable")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def text_value(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
        raise ValueError("Text is empty or exceeds the action limit.")


def validate(action, details):
    if action not in FIELDS or not isinstance(details, dict) or set(details) != FIELDS[action]:
        raise ValueError("Supply exactly the fields required for this GitHub action.")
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
    if "files" in details:
        files = details["files"]
        if not isinstance(files, list) or not 1 <= len(files) <= 32:
            raise ValueError("Submit one to 32 individually reviewable file changes.")
        paths = set()
        for entry in files:
            if not isinstance(entry, dict) or set(entry) != {"path", "text"}:
                raise ValueError("Each change requires a relative path and its complete UTF-8 text.")
            path = entry["path"]
            if (
                not isinstance(path, str)
                or not re.fullmatch(r"[A-Za-z0-9_. /-]{1,512}", path)
                or any(
                    part.casefold() in {"", ".", "..", ".git", ".codex", ".agents"}
                    for part in path.split("/")
                )
                or path.casefold().startswith(".github/workflows/")
                or path in paths
            ):
                raise ValueError("Invalid, duplicate or protected publication path.")
            if not isinstance(entry["text"], str) or len(entry["text"].encode()) > 262144:
                raise ValueError("File text exceeds 256 KiB.")
            paths.add(path)
    if len(canonical(details).encode()) > LIMIT // 2:
        raise ValueError("Publication proposal is too large.")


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
        else:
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


def propose(db, workspace, key, action, details, config, generation):
    if not isinstance(workspace, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", workspace):
        raise ValueError("Publication requires an assigned numbered GitHub issue worktree.")
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", key):
        raise ValueError("Use a unique request key of eight to 64 letters, digits, hyphens or underscores.")
    validate(action, details)
    scope = {
        "repository": config["githubOwner"] + "/" + config["githubRepo"],
        "base": config["baseBranch"],
        "generation": generation,
        "issue": int(workspace),
        "action": action,
        "details": details,
    }
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT * FROM proposals WHERE workspace=? AND request_key=?", (workspace, key)
        ).fetchone()
        if old:
            if any(json.loads(old["manifest"]).get(k) != v for k, v in scope.items()):
                raise ValueError("Request key already describes a different action.")
            return view(old)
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
        if desired in {"applying", "requested"} and manifest["action"] in {"publish_pull_request", "merge_pull_request"}:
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
        db.execute(
            "UPDATE proposals SET state='applied', receipt=? WHERE id=?", (canonical(receipt), identifier)
        )
        return view(lookup(db, identifier))


def execute(api, manifest, fingerprint, repository, repository_id, base, check_api=None):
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
    validate(action, d)
    root = "/repos/" + repository
    meta = api("GET", root)
    if meta["node_id"] != repository_id or meta["full_name"].casefold() != repository.casefold():
        raise ValueError("GitHub repository identity changed.")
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
        if (
            item["state"] != "open"
            or item["base"]["ref"] != base
            or item["head"]["repo"]["node_id"] != repository_id
            or item["base"]["repo"]["node_id"] != repository_id
            or not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", item["head"]["ref"])
            or item["head"]["sha"] != d["headSha"]
        ):
            raise TargetChanged("Pull request scope or reviewed head changed.")
        return item

    def make_commit(parent):
        tree = api("GET", root + "/git/commits/" + parent)["tree"]["sha"]
        directories = {}

        def file_mode(path):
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
                    return "100644"
                if index == len(parts) - 1 and entry["mode"] in {"100644", "100755"}:
                    return entry["mode"]
                if index == len(parts) - 1 or entry["type"] != "tree":
                    raise ValueError("Publication can only update regular files inside Git directories.")
                current = entry["sha"]
            raise ValueError("Invalid publication path.")

        entries = [
            {"path": f["path"], "mode": file_mode(f["path"]), "type": "blob", "content": f["text"]}
            for f in d["files"]
        ]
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
                "draft": False,
                "maintainer_can_modify": False,
            },
        )
        if result["head"]["sha"] != sha or result["base"]["ref"] != base:
            raise ValueError("Unexpected pull request receipt.")
    else:
        pr = reviewed_pr()
        path = root + f"/pulls/{d['number']}"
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
        elif action == "merge_pull_request":
            verify_base()
            if pr["draft"] or pr.get("mergeable") is False or pr.get("mergeable_state") in {"dirty", "draft"}:
                raise TargetChanged("The pull request is a draft or has merge conflicts.")
            if pr.get("mergeable") is not True or pr.get("mergeable_state") != "clean":
                raise MergeWaiting(pr.get("mergeable_state"))
            if check_api is not None:
                verify_merge_checks(check_api, repository_id, d)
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


def execute_approved(db, identifier, fingerprint, workspace, config, writer, api_factory=GitHub, *, automatic=False):
    desired = "applying" if writer else "requested"
    row = lookup(db, identifier, workspace)
    if row["digest"] != fingerprint:
        raise ValueError("Digest does not match the stored action.")
    if row["state"] in {"requested", "applying", "applied", "existing_pull_request"}:
        return view(row)
    manifest = json.loads(row["manifest"])
    expected = "pending" if automatic else "approved"
    if automatic and manifest["action"] == "merge_pull_request" and row["state"] == "waiting_for_checks":
        expected = "waiting_for_checks"
    if row["state"] != expected:
        raise ValueError("Action has not reached the required publication state.")
    if automatic and not writer:
        raise ValueError("The installed GitHub publication credential is unavailable.")
    api = api_factory(writer) if writer else None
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

    try:
        if automatic and manifest["action"] not in {"read_issue", "read_pull_request"}:
            issue = api("GET", f"/repos/{manifest['repository']}/issues/{manifest['issue']}")
            if issue.get("number") != manifest["issue"] or issue.get("state") != "open" or "pull_request" in issue:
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
        # This fixed check query is read-only. Only execute's mutation transport can mark a write as uncertain.
        receipt = execute(send, manifest, fingerprint, config["githubOwner"] + "/" + config["githubRepo"],
                          claimed["repositoryId"], config["baseBranch"], check_api=api if automatic else None)
    except Exception as exc:
        # A GitHub precondition (including pending checks) can be retried. A lost
        # response to a mutation must never cause a second publication.
        if not attempted_write:
            if isinstance(exc, ExistingPullRequest):
                with db:
                    db.execute("UPDATE proposals SET state='existing_pull_request',receipt=? WHERE id=? AND state='applying'",
                               (canonical({"number": exc.number}), identifier))
                return view(lookup(db, identifier))
            state = expected
            if automatic and isinstance(exc, MergeWaiting):
                state = "waiting_for_checks"
            elif expected == "waiting_for_checks" and isinstance(exc, TargetChanged):
                state = "stale"
            with db:
                db.execute("UPDATE proposals SET state=? WHERE id=? AND state='applying'", (state, identifier))
            if state == "waiting_for_checks" and isinstance(exc, MergeWaiting):
                return {**view(lookup(db, identifier)), "number": manifest["details"]["number"],
                        "mergeState": exc.state, "nextTool": "github_resume_work"}
        raise
    return complete(db, identifier, fingerprint, receipt)


def submit(db, workspace, args, config, generation, writer, api_factory=GitHub):
    proposal = propose(db, workspace, args["requestKey"], args["operation"], args["details"], config, generation)
    if config.get("githubPublicationMode") != "vm":
        return proposal
    return execute_approved(db, proposal["id"], proposal["digest"], workspace, config, writer, api_factory,
                            automatic=True)


def resume_work(db, workspace, config, generation, writer, api_factory=GitHub):
    if not isinstance(workspace, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", workspace):
        raise ValueError("Resume work from an assigned numbered GitHub issue worktree.")
    scope = {"issue": workspace, "repository": config["githubOwner"] + "/" + config["githubRepo"],
             "generation": generation, "base": config["baseBranch"]}
    published = issue_actions(db, scope, "publish_pull_request", ("applied",))
    result = {"publishedPullRequests": [row["published_number"] for row in published if row["published_number"]]}
    if config.get("githubPublicationMode") != "vm":
        return result
    waiting = [r for r in issue_actions(db, scope, "merge_pull_request", ("waiting_for_checks",))
               if r["expires"] > int(time.time())]
    if waiting:
        targets = {(r["target_number"], r["head_sha"], r["base_sha"]) for r in waiting}
        if len(targets) != 1:
            return {**result, "merge": {"state": "different_targets", "numbers": sorted({t[0] for t in targets})}}
        request = waiting[0]
        try:
            result["merge"] = execute_approved(db, request["id"], request["digest"], workspace, config, writer,
                                               api_factory, automatic=True)
        except TargetChanged as exc:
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
        if set(req) != {"workspace", "action", "arguments"}:
            raise ValueError("Invalid publication operation.")
        workspace, name, args = req["workspace"], req["action"], req["arguments"]
        creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
        config = json.loads((creds / "config").read_text())
        generation = (creds / "generation").read_text().strip()
        db = db_open()
        try:
            if name == "github_publication_actions" and not args:
                return {name: sorted(keys) for name, keys in FIELDS.items()}
            if name == "github_resume_work" and not args:
                return resume_work(db, workspace, config, generation, (creds / "writer").read_text().strip())
            if name == "github_propose" and set(args) == {"requestKey", "operation", "details"}:
                return submit(db, workspace, args, config, generation, (creds / "writer").read_text().strip())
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
            return execute_approved(db, args["id"], args["digest"], workspace, config, writer)
        finally:
            db.close()


def publish_once(exported, fingerprint, repository, repository_id, base, api, journal):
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
                raise ValueError(
                    "Publication was already attempted. Reconcile its effect on GitHub before recording a receipt."
                )
            db.execute("INSERT INTO attempts VALUES(?,NULL)", (fingerprint,))
        result = execute(api, exported["manifest"], fingerprint, repository, repository_id, base)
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
        exported = json.load(sys.stdin)
        return publish_once(
            exported,
            args.confirm,
            args.repository,
            args.repository_id,
            args.base,
            GitHub(os.environ["GITHUB_TOKEN"]),
            args.journal,
        )
    if os.geteuid() != 0:
        raise PermissionError("Only the VM operator can approve, claim or record publications.")
    db = db_open()
    try:
        row = lookup(db, args.id)
        if args.command == "review":
            return view(row, True)
        if not args.confirm or row["digest"] != args.confirm:
            raise ValueError("The complete reviewed digest is required.")
        if args.command == "approve":
            if not args.repository_id or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", args.repository_id):
                raise ValueError("Supply the expected immutable GitHub repository node ID.")
            return transition(
                db, args.id, args.confirm, "pending", "approved", repository_id=args.repository_id
            )
        if args.command == "claim":
            return transition(db, args.id, args.confirm, "requested", "applying")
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
