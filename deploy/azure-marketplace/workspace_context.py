"""Repository-scoped GitHub reads and public HTTPS reads for the Marketplace MCP."""
import base64
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import sys
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_reconciliation
from docs_draft_broker import GitHub

MAX_BODY = 512 * 1024
SOCKET = "/run/symphony-workspace/context.sock"

PR_FIELDS = """fragment Progress on PullRequest {
  number url state isDraft baseRefName baseRef { target { oid } } headRefName headRefOid mergeStateStatus reviewDecision repository { id }
  commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
}"""
ISSUE_PROGRESS = """query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) { id issue(number: $number) {
    closedByPullRequestsReferences(first: 100) { nodes { ...Progress } pageInfo { hasNextPage } }
  } }
}""" + PR_FIELDS

CHECK_DIAGNOSTICS = """query($owner: String!, $repo: String!, $head: GitObjectID!) {
  repository(owner: $owner, name: $repo) { object(oid: $head) { ... on Commit { oid statusCheckRollup {
    contexts(first: 40) { pageInfo { hasNextPage } nodes {
      ... on CheckRun { name conclusion detailsUrl annotations(first: 5) {
        nodes { annotationLevel path message } pageInfo { hasNextPage }
      } }
      ... on StatusContext { context state description targetUrl }
    } }
  } } } }
}"""
PULL_PROGRESS = """query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    ...Progress
    reviewThreads(first: 100) { nodes { isResolved isOutdated } pageInfo { hasNextPage } }
  } }
}""" + PR_FIELDS


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for _, _, _, _, entry in addresses:
            ip = ipaddress.ip_address(entry[0])
            if not ip.is_global or ip.is_multicast or (ip.version == 6 and ip.ipv4_mapped is not None):
                raise ValueError("Web reads require a public address.")
        # Pin the connection to the checked address while verifying TLS for the original hostname.
        for family, kind, proto, _, entry in addresses:
            transport = socket.socket(family, kind, proto)
            transport.settimeout(self.timeout)
            try:
                transport.connect(entry)
                self.sock = self._context.wrap_socket(transport, server_hostname=self.host)
                return
            except OSError:
                transport.close()
        raise ConnectionError("Public HTTPS endpoint unavailable.")


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.fragments = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.fragments.append(data.strip())


def fetch(url, hosts, headers=None, payload=None):
    for _ in range(4):
        parsed = urlsplit(url)
        if (len(url) > 4096 or parsed.scheme != "https" or parsed.hostname not in hosts or
                parsed.port not in {None, 443} or parsed.username is not None or parsed.password is not None or
                any(ord(ch) < 32 for ch in url)):
            raise ValueError("URL must use HTTPS on an approved web host.")
        conn = PublicHTTPS(parsed.hostname, timeout=8, context=ssl.create_default_context())
        try:
            target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            conn.request("POST" if payload is not None else "GET", target, body=payload,
                         headers={"User-Agent": "Symphony-Marketplace", **(headers or {})})
            response = conn.getresponse()
            if response.status in {301, 302, 303, 307, 308} and not headers:
                location = response.getheader("Location")
                if not location:
                    raise ValueError("Web redirect has no destination.")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ValueError(f"Remote service returned HTTP {response.status}.")
            data = response.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                raise ValueError("Response exceeds 512 KiB.")
            return url, response.getheader("Content-Type", "").split(";")[0].lower(), data
        finally:
            conn.close()
    raise ValueError("Too many web redirects.")


def read_web(url, hosts):
    url, kind, data = fetch(url, hosts)
    if kind in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
        return {"kind": "image", "mimeType": kind, "data": base64.b64encode(data).decode()}
    if not (kind.startswith("text/") or kind in {"application/json", "application/xml"}):
        raise ValueError("Request a text page or a supported image.")
    text = data.decode("utf-8", errors="replace")
    if kind == "text/html":
        page = PageText()
        page.feed(text)
        text = "\n".join(page.fragments)
    parsed = urlsplit(url)
    source = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return {"url": source, "text": text[:65536], "truncated": len(text) > 65536}


def github_context(action, number, config, token, page=1):
    base = "https://api.github.com/repos/" + "/".join(quote(config[k], safe="") for k in ("githubOwner", "githubRepo"))
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer " + token

    def get(path):
        return json.loads(fetch(base + path, {"api.github.com"}, headers)[2])

    def graphql(query, variables):
        payload = json.dumps({"query": query, "variables": variables}).encode()
        response = fetch("https://api.github.com/graphql", {"api.github.com"}, {**headers, "Content-Type": "application/json"}, payload)
        return json.loads(response[2])

    if action == "github_base_branch":
        branch = config["baseBranch"]
        return {"repositoryId": get("")["node_id"], "base": branch,
                "baseSha": get("/git/ref/heads/" + quote(branch, safe="/"))["object"]["sha"]}
    result = github_item(get, action, number, page)
    query = ISSUE_PROGRESS if action == "github_issue" else PULL_PROGRESS
    variables = {"owner": config["githubOwner"], "repo": config["githubRepo"], "number": number}
    try:
        document = graphql(query, variables)
        repository = document["data"]["repository"]
        if document.get("errors"):
            result["progressUnavailable"] = True
        if action == "github_issue":
            links = repository["issue"]["closedByPullRequestsReferences"]
            result["linkedPullRequests"] = [pr_progress(pr) for pr in links["nodes"]
                                            if pr["repository"]["id"] == repository["id"]]
            result["moreLinkedPullRequests"] = links["pageInfo"]["hasNextPage"]
        else:
            pr = repository["pullRequest"]
            if pr["headRefOid"] != result["headSha"]:
                raise ValueError("Pull request head changed during the read.")
            result["progress"] = pr_progress(pr)
            if result["progress"]["baseSha"]:
                result["baseSha"] = result["progress"]["baseSha"]
            threads = pr.get("reviewThreads")
            if threads is not None:
                result["reviewThreads"] = {
                    "unresolved": sum(not thread["isResolved"] for thread in threads["nodes"]),
                    "unresolvedOnCurrentDiff": sum(not thread["isResolved"] and not thread["isOutdated"]
                                                   for thread in threads["nodes"]),
                    "hasMore": threads["pageInfo"]["hasNextPage"],
                }
    except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
        result["progressUnavailable"] = True
    if (result.get("progress") or {}).get("checksState") in {"FAILURE", "ERROR"}:
        try:
            head = result["headSha"]
            document = graphql(CHECK_DIAGNOSTICS, {"owner": config["githubOwner"], "repo": config["githubRepo"], "head": head})
            commit = document["data"]["repository"]["object"]
            if commit["oid"] != head:
                raise ValueError("Check diagnostics belong to a different commit.")
            checks = commit["statusCheckRollup"]["contexts"]
            result["failedChecks"] = [failed_check(item) for item in checks["nodes"] if item and
                                      (item.get("conclusion") or item.get("state")) in
                                      {"FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STARTUP_FAILURE", "STALE"}]
            result["moreChecks"] = checks["pageInfo"]["hasNextPage"]
            if document.get("errors"):
                result["checkDiagnosticsUnavailable"] = True
        except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
            result["checkDiagnosticsUnavailable"] = True
    return result


def failed_check(item):
    if "context" in item:
        return {"name": item["context"], "state": item["state"], "url": item["targetUrl"], "description": item["description"]}
    annotations = item.get("annotations") or {}
    return {"name": item["name"], "state": item["conclusion"], "url": item["detailsUrl"],
            "annotations": [{"level": row["annotationLevel"], "path": row["path"], "message": row["message"][:1500]}
                            for row in annotations.get("nodes", []) if row],
            "moreAnnotations": (annotations.get("pageInfo") or {}).get("hasNextPage")}


def pr_progress(pr):
    head = pr["headRefOid"]
    commits = (pr.get("commits") or {}).get("nodes") or []
    commit = ((commits[0] or {}).get("commit") or {}) if commits else {}
    checks = (commit.get("statusCheckRollup") or {}).get("state") if commit.get("oid") == head else None
    return {"number": pr["number"], "url": pr["url"], "state": pr["state"], "draft": pr["isDraft"],
            "baseRef": pr["baseRefName"], "baseSha": ((pr.get("baseRef") or {}).get("target") or {}).get("oid"),
            "headRef": pr["headRefName"], "headSha": head,
            "mergeState": pr.get("mergeStateStatus"), "reviewDecision": pr.get("reviewDecision"),
            "checksState": checks}


def github_item(get, action, number, page=1):
    if type(number) is not int or not 1 <= number <= 2_147_483_647:
        raise ValueError("Supply a positive GitHub issue or pull request number.")
    if type(page) is not int or not 1 <= page <= 2_147_483_647:
        raise ValueError("Supply a positive comment page.")
    issue = get(f"/{'issues' if action == 'github_issue' else 'pulls'}/{number}")
    result = {key: issue.get(key) for key in ("number", "title", "state", "body", "html_url", "updated_at")}
    result["milestone"] = (issue.get("milestone") or {}).get("title")
    result["labels"] = [label["name"] for label in issue.get("labels", [])]
    def notes(route):
        rows = get(route + f"?per_page=10&page={page}")
        return [{"author": (row.get("user") or {}).get("login"), "body": row.get("body"),
                 "state": row.get("state"), "url": row.get("html_url")} for row in rows]
    result["comments"] = notes(f"/issues/{number}/comments")
    if action == "github_pull_request":
        base_branch = issue["base"].get("ref")
        base_sha = None
        if base_branch:
            try:
                base_sha = get("/git/ref/heads/" + quote(base_branch, safe="/"))["object"]["sha"]
            except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
                pass  # GitHub may have deleted the base of a closed PR.
        result.update(headSha=issue["head"]["sha"], baseSha=base_sha, merged=issue["merged"],
                      draft=issue.get("draft"), mergeable=issue.get("mergeable"), mergeState=issue.get("mergeable_state"))
        result["reviews"] = notes(f"/pulls/{number}/reviews")
        result["reviewComments"] = notes(f"/pulls/{number}/comments")
    result["nextPage"] = page + 1 if any(len(result.get(k, [])) == 10 for k in ("comments", "reviews", "reviewComments")) else None
    return result


def main():
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if not uid or uid != os.stat(SOCKET).st_uid:
            raise PermissionError("Unauthorized context client.")
        peer.settimeout(10)
        with peer.makefile("rb") as reader:
            line = reader.readline(16385)
        if len(line) > 16384 or not line.endswith(b"\n"):
            raise ValueError("Invalid context request.")
        request = json.loads(line)
        if set(request) != {"workspace", "action", "arguments"} or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", request["workspace"]):
            raise ValueError("Invalid context request.")
        action, args = request["action"], request["arguments"]
        creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
        if action == "read_web" and set(args) == {"url"} and isinstance(args["url"], str):
            result = read_web(args["url"], set(json.loads((creds / "catalog").read_text())["webHosts"]))
        elif action == "github_merge_conflicts" and {"number", "headSha", "baseSha"} <= set(args) <= {"number", "headSha", "baseSha", "path", "side"}:
            token = (creds / "github").read_text().strip()
            result = git_reconciliation.preview(GitHub(token), token, json.loads((creds / "config").read_text()), request["workspace"], args)
        elif (action == "github_base_branch" and not args or
              action in {"github_issue", "github_pull_request"} and {"number"} <= set(args) <= {"number", "page"}):
            result = github_context(action, args.get("number"), json.loads((creds / "config").read_text()),
                                    (creds / "github").read_text().strip(), args.get("page", 1))
        else:
            raise ValueError("Unsupported context request.")
        print(json.dumps({"result": result}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError, http.client.HTTPException) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ValueError) else "Context service unavailable."}), flush=True)
