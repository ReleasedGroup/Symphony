"""Broker-side publisher for the single README installation-heading repair."""
import hashlib
import json
import re
from urllib.parse import urlencode, quote
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

PATH = "README.md"
OLD = "## Instalation"
NEW = "## Installation"
PROFILE = "docs-install-heading-v1"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    """Use the publisher's credential exclusively at the configured GitHub API origin."""
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect())

    def __call__(self, method, path, body=None, optional=False):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("GitHub requires an API path.")
        request = Request("https://api.github.com" + path, method=method,
                          data=None if body is None else json.dumps(body).encode(),
                          headers={"Authorization": "Bearer " + self.token, "User-Agent": "Symphony-publisher",
                                   "Content-Type": "application/json", "Accept": "application/vnd.github+json"})
        try:
            with self.opener.open(request, timeout=10) as response:
                if response.status not in (200, 201):
                    raise ValueError(f"GitHub publication request failed (HTTP {response.status})")
                raw = response.read(2**21 + 1)
        except HTTPError as exc:
            if optional and exc.code == 404:
                return None
            raise ValueError(f"GitHub publication request failed (HTTP {exc.code})") from None
        if len(raw) > 2**21:
            raise ValueError("GitHub response too large")
        return json.loads(raw)


def issue_revision(issue):
    fields = [issue[k] for k in ("node_id", "updated_at", "title", "body")]
    fields.append(sorted(label["name"] for label in issue["labels"]))
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()


def publish(api, repo, repo_id, base, labels, number, revision, base_sha, files, authorized):
    """Policy, revision, base and authorization callback come from the trusted controller.
    Only files comes from the worker. Never apply a worker-supplied Git patch.
    """
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or any(part in (".", "..") for part in repo.split("/"))
            or type(number) is not int or number <= 0 or not re.fullmatch("[0-9a-f]{64}", revision)
            or not re.fullmatch("[0-9a-f]{40}", base_sha) or "symphony-approved" not in labels
            or not base or base.startswith("symphony-docs/")):
        raise ValueError("invalid trusted scope")
    root = "/repos/" + repo
    head = f"symphony-docs/{number}-{revision}"
    def check():
        if not authorized():
            raise ValueError("authorization inactive")
        if api("GET", root)["node_id"] != repo_id:
            raise ValueError("repository changed")
        issue = api("GET", f"{root}/issues/{number}")
        if (issue["repository_url"] != "https://api.github.com" + root or issue["number"] != number
                or issue["state"] != "open" or "pull_request" in issue
                or issue["body"] != PROFILE or not set(labels).issubset(v["name"] for v in issue["labels"])
                or issue_revision(issue) != revision):
            raise ValueError("issue no longer eligible")
        if api("GET", root + "/git/ref/heads/" + quote(base, safe="/"))["object"]["sha"] != base_sha:
            raise ValueError("base moved")
        if not authorized():
            raise ValueError("authorization expired")
        return issue["updated_at"]

    timestamp = check()
    tree = api("GET", root + "/git/commits/" + base_sha)["tree"]["sha"]
    listing = api("GET", root + "/git/trees/" + tree)
    entry = next((item for item in listing["tree"] if item["path"] == PATH), None)
    if listing["truncated"] or not entry or entry["mode"] != "100644" or entry["type"] != "blob":
        raise ValueError("unsupported source file")
    import base64
    blob = api("GET", root + "/git/blobs/" + entry["sha"])
    source = base64.b64decode(blob["content"]).decode("utf-8")
    lines = source.split("\n")
    if lines.count(OLD) != 1 or NEW in lines:
        raise ValueError("repair does not apply")
    lines[lines.index(OLD)] = NEW
    expected = "\n".join(lines)
    if files != {PATH: expected}:
        raise ValueError("unapproved worker output")
    owner = repo.split("/")[0]
    query = urlencode(dict(state="all", head=owner + ":" + head, base=base))
    previous = api("GET", root + "/pulls?" + query)
    if previous:
        raise ValueError("issue revision already submitted")
    check()
    tree_sha = api("POST", root + "/git/trees", dict(base_tree=tree, tree=[
        dict(path=PATH, mode="100644", type="blob", content=expected)]))["sha"]
    identity = dict(name="Symphony docs broker", email="symphony@users.noreply.github.com", date=timestamp)
    commit = api("POST", root + "/git/commits", dict(message="Correct installation heading",
                 tree=tree_sha, parents=[base_sha], author=identity, committer=identity))["sha"]
    ref = root + "/git/ref/heads/" + head
    existing = api("GET", ref, optional=True)
    if existing is None:
        check()
        api("POST", root + "/git/refs", dict(ref="refs/heads/" + head, sha=commit))
    if api("GET", ref)["object"]["sha"] != commit:
        raise ValueError("publication branch collision")
    check()
    result = api("POST", root + "/pulls", dict(title="Correct installation heading", base=base,
                 head=head, body=f"Documentation proposal for #{number}. Human review required.",
                 draft=True, maintainer_can_modify=False))
    if not result["draft"] or result["head"]["sha"] != commit or result["base"]["sha"] != base_sha:
        raise ValueError("unexpected GitHub publication receipt; inspect before retry")
    return result["number"]
