"""Inspect an owned PR's three-way merge and advance its head to a resolved two-parent commit."""
import base64
import json
from contextlib import contextmanager
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import quote

SHA = re.compile(r"[0-9a-f]{40}")
REGULAR = {"100644", "100755"}
TEXT_LIMIT = 256 * 1024
SUPPORTED_CONFLICTS = {"CONFLICT (contents)", "CONFLICT (modify/delete)", "CONFLICT (binary)"}


WORKFLOW_DIRECTORY = ".github/workflows"
WORKFLOW_FILE = re.compile(r"\.github/workflows/[A-Za-z0-9_. -]+\.ya?ml")


class RefRejected(ValueError):
    """The remote returned a definite rejection for the one ref we tried to update."""


class UntrustedWorkflow(ValueError):
    """The operator's current path policy denied a proposed GitHub write."""


def trusted_workflow_paths(catalog):
    paths = catalog.get("trustedWorkflowPaths", [])
    if (not isinstance(paths, list)
            or any(not isinstance(p, str) or len(p) > 512 or not WORKFLOW_FILE.fullmatch(p) for p in paths)
            or len(set(paths)) != len(paths)):
        raise ValueError("Trusted workflows must be distinct, exact .yml or .yaml paths directly under .github/workflows/.")
    return frozenset(paths)


def publication_config(credentials):
    config = json.loads((credentials / "config").read_bytes())
    path = credentials / "catalog"
    catalog = json.loads(path.read_bytes()) if path.is_file() else {}
    # Only the operator catalog carried by systemd can grant workflow publication.
    config["trustedWorkflowPaths"] = catalog.get("trustedWorkflowPaths", [])
    return config


def workflow_path(path):
    return isinstance(path, str) and (path.casefold() == WORKFLOW_DIRECTORY
                                       or path.casefold().startswith(WORKFLOW_DIRECTORY + "/"))


def require_trusted_workflow(path, trusted):
    if workflow_path(path) and path not in trusted:
        raise UntrustedWorkflow(f"Workflow path {path!r} is protected. Add its exact path to Trusted workflows in the operator tool catalog.")


def editable_path(path, trusted=()):
    return (isinstance(path, str) and bool(re.fullmatch(r"[A-Za-z0-9_. /-]{1,512}", path))
            and all(part.casefold() not in {"", ".", "..", ".git", ".codex", ".agents"} for part in path.split("/"))
            and (not workflow_path(path) or path in trusted))


# GitHub's immutable public account ID for Dependabot on github.com.
DEPENDABOT_USER_ID = 49699333
ISSUE_BRANCH = r"symphony/issue-[1-9][0-9]*-[0-9a-f]{32}"
PR_NUMBER = r"#[1-9][0-9]{0,9}"
PR_REFERENCE = rf"(?:(?:prs?|pull requests?) )?{PR_NUMBER}"
PR_NUMBER_LIST = rf"{PR_REFERENCE}(?:(?:, ?(?:and )?| and | ?& ?){PR_REFERENCE})*"
DEPENDENCY_ASSIGNMENT = re.compile(
    r"(?:please )?(?:(?:resolve|review) and )?merge (?:all (?:open )?|open )?"
    r"(?:(?:dependency|dependabot) (?:prs|pull requests|updates)|"
    rf"(?:(?:dependency|dependabot) )?(?P<targets>{PR_NUMBER_LIST}))[.!]?", re.I)


class DependencyAssignmentDenied(ValueError):
    """The assigned GitHub issue does not authorize this dependency merge."""


def dependency_assignment(title, body=None):
    """Return 'all', the PR numbers both directives permit, or None for no assignment."""
    numbered = []
    bulk = False
    for text in (title, body):
        if isinstance(text, str):
            match = DEPENDENCY_ASSIGNMENT.fullmatch(" ".join(text.split()))
            if match:
                targets = match["targets"]
                if targets is None:
                    bulk = True
                else:
                    numbered.append(frozenset(int(ref[1:]) for ref in re.findall(PR_NUMBER, targets)))
    if numbered:
        return frozenset.intersection(*numbered) or None
    return "all" if bulk else None


def dependabot_ref(branch):
    # Dependabot supports slash, hyphen and underscore as its branch-name separator.
    return isinstance(branch, str) and branch.startswith(("dependabot/", "dependabot-", "dependabot_"))


def dependabot_pr(pr):
    author = pr.get("user") or {}
    return (author.get("id") == DEPENDABOT_USER_ID and author.get("login") == "dependabot[bot]"
            and author.get("type") == "Bot" and dependabot_ref((pr.get("head") or {}).get("ref")))


def scoped_branch(pr, repository_id, base, head_sha, *, allow_closed=False):
    head, target = pr.get("head") or {}, pr.get("base") or {}
    branch = head.get("ref") or ""
    states = {"open", "closed"} if allow_closed else {"open"}
    if (not repository_id or not isinstance(head_sha, str) or not SHA.fullmatch(head_sha)
            or not isinstance(branch, str) or pr.get("state") not in states or target.get("ref") != base or not branch or branch == base
            or (head.get("repo") or {}).get("node_id") != repository_id
            or (target.get("repo") or {}).get("node_id") != repository_id or head.get("sha") != head_sha):
        raise ValueError("Pull request scope or reviewed head changed.")
    return branch


def owned_branch(pr, repository_id, base, issue, head_sha, *, allow_closed=False):
    branch = scoped_branch(pr, repository_id, base, head_sha, allow_closed=allow_closed)
    if not re.fullmatch(rf"symphony/issue-{int(issue)}-[0-9a-f]{{32}}", branch):
        raise ValueError("Pull request scope or reviewed head changed.")
    return branch


def assigned_pr_branch(api, repository, pr, repository_id, base, issue_number, pr_number, head_sha):
    if not dependabot_pr(pr):
        return owned_branch(pr, repository_id, base, issue_number, head_sha)
    branch = scoped_branch(pr, repository_id, base, head_sha)
    if pr.get("number") != pr_number:
        raise ValueError("GitHub returned a different dependency pull request.")
    root = "/repos/" + repository
    issue = api("GET", f"{root}/issues/{int(issue_number)}")
    scope = dependency_assignment(issue.get("title"), issue.get("body"))
    if (issue.get("number") != int(issue_number) or issue.get("state") != "open" or "pull_request" in issue
            or (scope != "all" and pr_number not in (scope or ()))):
        raise DependencyAssignmentDenied(
            "This issue does not assign the requested Dependabot merge. "
            "Use an open issue that requests all Dependabot PRs or names this PR in its merge instruction.")
    login = (issue.get("user") or {}).get("login")
    permission = api("GET", root + "/collaborators/" + quote(login, safe="") + "/permission") if login else {}
    if permission.get("permission") not in {"admin", "maintain", "write"}:
        raise DependencyAssignmentDenied("Dependabot merges require an assignment created by someone with write access to this repository.")
    return branch


def validate_resolutions(rows, trusted=()):
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("Supply up to 32 conflict resolutions.")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) not in ({"path", "text"}, {"path", "take"}):
            raise ValueError("Resolve each path with UTF-8 text or take its head or base version.")
        require_trusted_workflow(row["path"], trusted)
        if not editable_path(row["path"], trusted) or row["path"] in seen:
            raise ValueError("Invalid, duplicate or protected resolution path.")
        seen.add(row["path"])
        if "take" in row and row["take"] not in ("head", "base"):
            raise ValueError("Choose the head or base version.")
        if "text" in row:
            text = row["text"]
            if not isinstance(text, str) or "\0" in text or len(text.encode()) > TEXT_LIMIT:
                raise ValueError("Conflict text must be UTF-8 and at most 256 KiB.")
            if re.search(r"^(?:<{7,}|>{7,}|\|{7,})(?: |$)", text, re.MULTILINE):
                raise ValueError("Remove the Git conflict markers before publishing the resolution.")


class MergePlan:
    def __init__(self, directory, env, head, base, timeout=110, *, trusted=(), read_only=False):
        self.directory, self.env = directory, env
        self.head, self.base = head, base
        self.deadline = time.monotonic() + timeout
        self.trusted = trusted
        self.read_only = read_only

    def git(self, *args, data=None, accepted=(0,), env=None, stdout=subprocess.PIPE):
        try:
            result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false",
                                     "-c", "merge.conflictStyle=diff3", *args], cwd=self.directory,
                                    env=self.env if env is None else env, input=data or b"",
                                    stdout=stdout, stderr=subprocess.DEVNULL,
                                    timeout=max(0.1, self.deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Git could not finish the PR reconciliation in time. Read the current revisions and retry.") from exc
        if result.returncode not in accepted:
            raise ValueError(f"Git could not complete {args[0]} for the reviewed revisions.")
        return result

    def oid(self, *args, **options):
        value = self.git(*args, **options).stdout.decode("ascii").strip()
        if not SHA.fullmatch(value):
            raise ValueError("Git returned an unexpected object ID.")
        return value

    def inspect(self):
        result = self.git("merge-tree", "--write-tree", "--messages", "-z", self.head, self.base, accepted=(0, 1))
        records = iter(result.stdout.split(b"\0"))
        self.tree = next(records).decode("ascii")
        if not SHA.fullmatch(self.tree):
            raise ValueError("Git returned an invalid merge tree.")
        self.conflicts = {}
        self.unsupported = set()
        for record in records:
            if not record:
                break
            meta, path = record.split(b"\t", 1)
            mode, oid, stage = meta.decode("ascii").split()
            self.conflicts.setdefault(path.decode("utf-8", errors="backslashreplace"), {})[int(stage)] = (mode, oid)
        for count in records:
            if not count:
                break
            paths = [next(records).decode("utf-8", errors="backslashreplace") for _ in range(int(count))]
            kind = next(records).decode("utf-8")
            next(records)  # The display message is free-form; the preceding type is stable.
            if kind.startswith("CONFLICT") and (kind not in SUPPORTED_CONFLICTS or not set(paths) <= self.conflicts.keys()):
                self.unsupported.add(kind)
        if result.returncode and not self.conflicts:
            self.unsupported.add("structural conflict")
        if len(self.conflicts) > 32:
            self.unsupported.add("more than 32 conflicted paths")
        for path, stages in self.conflicts.items():
            if not editable_path(path, self.trusted) or any(mode not in REGULAR for mode, _ in stages.values()):
                self.unsupported.add("protected path or non-regular file")

    def preview(self, path=None, side="merged"):
        summary = {"headSha": self.head, "baseSha": self.base, "conflictCount": len(self.conflicts), "conflicts": sorted(self.conflicts)[:32],
                   "unsupported": sorted(self.unsupported)}
        if path is None:
            return summary
        if path not in self.conflicts or not editable_path(path, self.trusted) or side not in ("merged", "ancestor", "head", "base"):
            raise ValueError("Choose a reported conflict path and a valid side.")
        stage = self.conflicts[path]
        if any(mode not in REGULAR for mode, _ in stage.values()):
            raise ValueError("This path is not a regular file.")
        if side == "merged":
            obj = self.tree + ":" + path
        else:
            number = {"ancestor": 1, "head": 2, "base": 3}[side]
            obj = stage[number][1] if number in stage else None
        file = {"path": path, "side": side, "exists": obj is not None}
        if obj is not None:
            size = int(self.git("cat-file", "-s", obj).stdout)
            file["bytes"] = size
            if size <= TEXT_LIMIT:
                content = self.git("cat-file", "blob", obj).stdout
                if b"\0" not in content:
                    try:
                        file["text"] = content.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
        return {**summary, "file": file}

    def diff_check(self):
        ancestor = self.oid("merge-base", self.base, self.head)
        # Compare only what the PR introduces, even when its target has advanced.
        with tempfile.TemporaryFile() as diagnostics:
            checked = self.git("diff", "--check", "--no-color", "--no-ext-diff", "--no-textconv", ancestor, self.head, "--",
                               env={**self.env, "GIT_ATTR_SOURCE": self.head}, accepted=(0, 2), stdout=diagnostics)
            diagnostics.seek(0)
            output = diagnostics.read(16385)
        return {"headSha": self.head, "baseSha": self.base, "mergeBaseSha": ancestor, "exitCode": checked.returncode,
                "output": output[:16384].decode("utf-8", errors="replace"), "truncated": len(output) > 16384}

    def source(self, args):
        """Read actual Git objects at the two fetched revisions without checking them out over local work."""
        path, side, offset = args.get("path"), args.get("side", "base"), args.get("offset", 0)
        if side not in ("head", "base") or type(offset) is not int or offset < 0:
            raise ValueError("Choose the base or head and a non-negative page offset.")
        result = {"headSha": self.head, "baseSha": self.base}
        if path is None:
            if "side" in args:
                raise ValueError("Supply a path to select its base or head version.")
            paths = self.git("diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv",
                             "-z", self.base, self.head, "--").stdout.split(b"\0")[:-1]
            return {**result, "changedPaths": [p.decode("utf-8", errors="backslashreplace") for p in paths[offset:offset + 50]],
                    "nextOffset": offset + 50 if len(paths) > offset + 50 else None}

        if (not isinstance(path, str) or not 0 < len(path) <= 1024 or "\\" in path or
                any(ord(ch) < 32 or ord(ch) == 127 for ch in path) or
                path != "." and any(part.casefold() in ("", ".", "..", ".git") for part in path.split("/"))):
            raise ValueError("Choose a repository-relative path or . for the root directory.")
        commit = self.base if side == "base" else self.head
        result.update(path=path, side=side, commit=commit)
        tree = commit
        if path != ".":
            row = self.git("ls-tree", "-z", commit, "--", ":(literal)" + path).stdout
            if not row:
                return {**result, "exists": False}
            mode, kind, oid = row.split(b"\t", 1)[0].decode("ascii").split()
            result.update(exists=True, mode=mode, oid=oid)
            if kind != "tree":
                if offset:
                    raise ValueError("The offset selects a directory or changed-path page.")
                if mode not in REGULAR:
                    return {**result, "kind": "symlink" if mode == "120000" else "submodule"}
                size = int(self.git("cat-file", "-s", oid).stdout)
                result.update(kind="file", bytes=size)
                if size > TEXT_LIMIT:
                    return {**result, "tooLarge": True}
                contents = self.git("cat-file", "blob", oid).stdout
                try:
                    if b"\0" not in contents:
                        return {**result, "text": contents.decode("utf-8")}
                except UnicodeDecodeError:
                    pass
                return {**result, "base64": base64.b64encode(contents).decode("ascii")}
            tree = oid
        rows = self.git("ls-tree", "-z", tree).stdout.split(b"\0")[:-1]
        entries = []
        for row in rows[offset:offset + 50]:
            metadata, name = row.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            entries.append({"name": name.decode("utf-8", errors="backslashreplace"), "type": kind, "mode": mode, "oid": oid})
        return {**result, "exists": True, "kind": "directory", "entries": entries,
                "nextOffset": offset + 50 if len(rows) > offset + 50 else None}

    def resolve(self, resolutions, number, base_name, created):
        validate_resolutions(resolutions, self.trusted)
        if self.unsupported:
            raise ValueError("This merge needs a structural or protected-file resolution: " + ", ".join(sorted(self.unsupported)))
        if set(self.conflicts) != {row["path"] for row in resolutions}:
            raise ValueError("Provide exactly one resolution for every reported conflict. Read github_merge_conflicts again.")
        if self.git("merge-base", "--is-ancestor", self.base, self.head, accepted=(0, 1)).returncode == 0:
            return self.head
        self.git("read-tree", self.tree)
        index = bytearray()
        for row in resolutions:
            stages = self.conflicts[row["path"]]
            if "take" in row:
                entry = stages.get(2 if row["take"] == "head" else 3)
                mode, oid = entry or ("0", "0" * 40)
            else:
                modes = {mode for stage, (mode, _) in stages.items() if stage in (2, 3)}
                if len(modes) != 1:
                    raise ValueError("Choose a complete side when the file modes differ.")
                mode = modes.pop()
                oid = self.oid("hash-object", "-w", "--stdin", data=row["text"].encode())
            index.extend(f"{mode} {oid}\t{row['path']}\0".encode())
        if index:
            self.git("update-index", "-z", "--index-info", data=index)
        tree = self.oid("write-tree")
        date = f"@{int(created)} +0000"
        env = {**self.env, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
               "GIT_AUTHOR_NAME": "Symphony", "GIT_COMMITTER_NAME": "Symphony",
               "GIT_AUTHOR_EMAIL": "symphony@users.noreply.github.com", "GIT_COMMITTER_EMAIL": "symphony@users.noreply.github.com"}
        return self.oid("commit-tree", tree, "-p", self.head, "-p", self.base, "-m", f"Merge {base_name} into PR #{number}", env=env)

    def push(self, branch, commit):
        if self.read_only:
            raise ValueError("A source inspection cannot update a Git ref.")
        # The lease compares the old remote SHA atomically. The candidate always fast-forwards that exact head.
        if self.oid("rev-parse", commit + "^1") != self.head or self.oid("rev-parse", commit + "^2") != self.base:
            raise ValueError("The resolution commit has unexpected parents.")
        ref = "refs/heads/" + branch
        result = self.git("push", "--porcelain", "--force-with-lease=" + ref + ":" + self.head, "origin", commit + ":" + ref,
                          accepted=(0, 1))
        if result.returncode:
            if any(line.startswith(b"!\t") and (b"[rejected]" in line or b"[remote rejected]" in line)
                   for line in result.stdout.splitlines()):
                raise RefRejected("GitHub rejected the PR branch update. Read the current head and branch rules before retrying.")
            raise ValueError("Git could not confirm the PR branch update. Resume the recorded reconciliation.")


@contextmanager
def open_plan(repository, branch, base_name, head, base, token, timeout=110, *, inspect_merge=True, trusted=()):
    if (not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository) or repository.split("/")[1] in (".", "..")
            or not (re.fullmatch(ISSUE_BRANCH, branch) or (not inspect_merge and dependabot_ref(branch))) or branch == base_name
            or not SHA.fullmatch(head) or not SHA.fullmatch(base)):
        raise ValueError("Invalid repository or revisions for PR reconciliation.")
    if not token:
        raise ValueError("The installed GitHub credential is unavailable for reconciliation.")
    url = "https://github.com/" + repository + ".git"
    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    with tempfile.TemporaryDirectory(prefix="symphony-merge-") as directory:
        env = {"PATH": os.defpath, "HOME": directory, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http." + url + ".extraHeader",
               "GIT_CONFIG_VALUE_0": "Authorization: Basic " + auth}
        for name in ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY"):
            if name in os.environ:
                env[name] = os.environ[name]
        plan = MergePlan(directory, env, head, base, timeout, trusted=trusted, read_only=not inspect_merge)
        plan.git("init", "--bare", "--quiet")
        plan.git("check-ref-format", "refs/heads/" + base_name)
        plan.git("check-ref-format", "refs/heads/" + branch)
        plan.git("remote", "add", "origin", url)
        plan.git("fetch", "--no-tags", "--filter=blob:none", "origin",
                 f"refs/heads/{branch}:refs/symphony/head", f"refs/heads/{base_name}:refs/symphony/base")
        if plan.oid("rev-parse", "refs/symphony/head") != head or plan.oid("rev-parse", "refs/symphony/base") != base:
            raise ValueError("The PR head or base moved. Read both revisions and prepare a new resolution.")
        if inspect_merge:
            plan.inspect()
        yield plan


def preview(api, token, config, workspace, args, *, source=False, diff_check=False):
    if (not isinstance(workspace, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", workspace)
            or type(args.get("number")) is not int or not 1 <= args["number"] <= 2_147_483_647
            or not all(isinstance(args.get(key), str) and SHA.fullmatch(args[key]) for key in ("headSha", "baseSha"))
            or ("side" in args and "path" not in args)):
        raise ValueError("Provide the assigned PR number and the full current head and base SHAs.")
    repo = config["githubOwner"] + "/" + config["githubRepo"]
    root, base_name = "/repos/" + repo, config["baseBranch"]
    identity = api("GET", root)
    if identity["full_name"].casefold() != repo.casefold():
        raise ValueError("GitHub repository identity changed.")
    pr = api("GET", root + f"/pulls/{args['number']}")
    read_only = source or diff_check
    if read_only:
        branch = assigned_pr_branch(api, repo, pr, identity["node_id"], base_name, workspace, args["number"], args["headSha"])
    else:
        branch = owned_branch(pr, identity["node_id"], base_name, workspace, args["headSha"])
    if api("GET", root + "/git/ref/heads/" + quote(base_name, safe="/"))["object"]["sha"] != args["baseSha"]:
        raise ValueError("The configured base moved. Read github_base_branch again.")
    with open_plan(repo, branch, base_name, args["headSha"], args["baseSha"], token, timeout=45, inspect_merge=not read_only,
                   trusted=trusted_workflow_paths(config)) as plan:
        if diff_check:
            return plan.diff_check()
        return plan.source(args) if source else plan.preview(args.get("path"), args.get("side", "merged"))
