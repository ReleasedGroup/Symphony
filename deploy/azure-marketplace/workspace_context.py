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
LOG_PAGE = 16 * 1024
LOG_SAMPLE = 128 * 1024
LIST_SIZE = 10
FAILED = {"failure", "error", "timed_out", "action_required", "cancelled", "startup_failure", "stale"}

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
    timelineItems(itemTypes: [CONVERT_TO_DRAFT_EVENT, READY_FOR_REVIEW_EVENT], last: 1) { nodes {
      __typename
      ... on ConvertToDraftEvent { createdAt actor { login } }
      ... on ReadyForReviewEvent { createdAt actor { login } }
    } }
    reviewThreads(first: 100) { nodes { isResolved isOutdated } pageInfo { hasNextPage } }
  } }
}""" + PR_FIELDS


class RemoteStatus(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Remote service returned HTTP {status}.")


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
                raise RemoteStatus(response.status)
            data = response.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                raise ValueError("Response exceeds 512 KiB.")
            return url, response.getheader("Content-Type", "").split(";")[0].lower(), data
        finally:
            conn.close()
    raise ValueError("Too many web redirects.")


def read_web(url, hosts):
    try:
        url, kind, data = fetch(url, hosts)
    except ValueError as error:
        source = urlsplit(url)
        if ((source.hostname == "github.com" and (source.path.startswith("/user-attachments/") or
                re.fullmatch(r"/[^/]+/[^/]+/(?:files|assets)/[^/]+/[^/]+", source.path))) or
                (source.hostname == "img.marker.io" and re.fullmatch(r"/s/[0-9a-fA-F]{24}/[0-9]+", source.path))):
            raise ValueError("Use github_download_attachment with this original issue or linked PR attachment URL.") from None
        raise
    if kind == "image/jpg":
        kind = "image/jpeg"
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


def read_log_range(response, offset, size):
    """Return original bytes, total length when available, and whether another page exists."""
    if response.status == 206:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.getheader("Content-Range") or "")
        if not match:
            raise ValueError("GitHub returned an invalid job log range.")
        first, last, total = map(int, match.groups())
        if first != offset or not first <= last < min(first + size, total):
            raise ValueError("GitHub returned a different job log range.")
        data = response.read(last - first + 2)
        if len(data) != last - first + 1:
            raise ValueError("GitHub returned an incomplete job log page.")
        return data, total, last + 1 < total
    if response.status == 416:
        match = re.fullmatch(r"bytes \*/(\d+)", response.getheader("Content-Range") or "")
        if match and offset == int(match[1]):
            return b"", offset, False
        raise ValueError("Offset is outside this job log.")
    if response.status != 200:
        raise RemoteStatus(response.status)
    # Some downloads return the complete stream. Keep both the skip and the returned page bounded.
    if offset > 8 * 1024 * 1024:
        raise ValueError("The log server did not support this byte range.")
    remaining = offset
    while remaining:
        discarded = response.read(min(65536, remaining))
        if not discarded:
            raise ValueError("Offset is outside this job log.")
        remaining -= len(discarded)
    data = response.read(size + 1)
    length = response.getheader("Content-Length") or ""
    total = int(length) if length.isdigit() else None
    if total is not None and len(data) != min(size + 1, total - offset):
        raise ValueError("GitHub returned an incomplete job log page.")
    more = len(data) > size
    return data[:size], total if more else offset + len(data), more


def job_log_window(base, headers, job_id, offset, size):
    # Only the repository-scoped GitHub API receives the credential. GitHub chooses the download URL.
    url = f"{base}/actions/jobs/{job_id}/logs"
    for hop in range(4):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        allowed = host == "api.github.com" or hop > 0 and host.endswith((".actions.githubusercontent.com", ".blob.core.windows.net"))
        if (not allowed or parsed.scheme != "https" or parsed.port not in (None, 443) or
                parsed.username is not None or parsed.password is not None or len(url) > 16384 or
                any(ord(ch) < 32 for ch in url)):
            raise ValueError("GitHub returned an unsupported job log download location.")
        conn = PublicHTTPS(host, timeout=8, context=ssl.create_default_context())
        try:
            target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            request_headers = {"User-Agent": "Symphony-Marketplace", "Range": f"bytes={offset}-{offset + size - 1}",
                               "Accept-Encoding": "identity"}
            if hop == 0:
                request_headers.update(headers)
            conn.request("GET", target, headers=request_headers)
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise ValueError("GitHub returned an empty job log download location.")
                url = urljoin(url, location)
                continue
            return read_log_range(response, offset, size)
        finally:
            conn.close()
    raise ValueError("Too many GitHub job log redirects.")


def mask_log(data, token):
    # Preserve byte positions so a credential spanning two requested pages is masked on both.
    if token:
        value = token.encode()
        data = data.replace(value, b"*" * len(value))
    pattern = rb"(?i)(?:\b(?:github_pat_\w+|gh[opusr]_[A-Za-z0-9]+)\b|(\bauthorization[ \t]*[:=][ \t]*(?:bearer|basic)[ \t]+|[?&](?:sig|x-amz-signature|access_token)=)[^&\s\"'<>]+)"
    def mask(match):
        prefix = match[1] or b""
        return prefix + b"*" * (len(match[0]) - len(prefix))
    return re.sub(pattern, mask, data)


def log_text(data):
    text = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]", "", text)


def failure_excerpt(windows, steps):
    intervals = [(step["started_at"][:19], step["completed_at"][:19]) for step in steps
                 if step.get("started_at") and step.get("completed_at")]
    selected = []
    for sample in windows:
        in_step = False
        for line in sample.splitlines():
            if re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", line):
                in_step = any(start <= line[:19] <= end for start, end in intervals)
            if in_step:
                selected.append(line)
    lines = selected or "\n".join(windows).splitlines()
    text = "\n".join(lines)
    if len(text) <= LOG_PAGE:
        return text
    # Long builds can bury the compiler or test diagnostic well before an exit-code annotation.
    diagnostic = re.compile(r"##\[error\]|\berror\b|\bfatal\b|\bexception\b|\bfailed\b|Traceback", re.I)
    indices = {i for i, line in enumerate(lines) if diagnostic.search(line)}
    context = "\n".join(line for i, line in enumerate(lines) if {i - 1, i, i + 1} & indices)
    text = context or text
    if len(text) > LOG_PAGE:
        return text[:LOG_PAGE // 2] + "\n…\n" + text[-LOG_PAGE // 2:]
    return text


def actions_job(job):
    failed = [step for step in job.get("steps", []) if step.get("conclusion") in FAILED]
    return {"jobId": job["id"], "name": job["name"], "status": job["status"], "conclusion": job.get("conclusion"),
            "url": job["html_url"], "failedSteps": [{"number": step["number"], "name": step["name"],
                                                      "conclusion": step["conclusion"]} for step in failed]}


def job_output(job, window, token, offset):
    if job["status"] != "completed":
        raise ValueError("GitHub makes the job log available after the job completes.")
    if offset is not None:
        overlap = max(512, len(token.encode()))
        start = max(0, offset - overlap)
        index = offset - start
        raw, total, more = window(job["id"], start, index + LOG_PAGE + overlap)
        if index > len(raw):
            raise ValueError("Offset is outside this job log.")
        end = min(index + LOG_PAGE, len(raw))
        # Keep a UTF-8 character on one page when following nextOffset.
        for _ in range(3):
            if end == len(raw) or raw[end] & 0xc0 != 0x80:
                break
            end -= 1
        return {"view": "page", "log": log_text(mask_log(raw, token)[index:end]), "totalBytes": total,
                "offset": offset, "nextOffset": start + end if more or end < len(raw) else None}
    raw, total, more = window(job["id"], 0, LOG_SAMPLE)
    samples = [log_text(mask_log(raw, token))]
    if more and total is not None:
        tail, _, _ = window(job["id"], max(len(raw), total - LOG_SAMPLE), LOG_SAMPLE)
        samples.append(log_text(mask_log(tail, token)))
    steps = [step for step in job.get("steps", []) if step.get("conclusion") in FAILED]
    return {"view": "excerpt", "log": failure_excerpt(samples, steps), "firstOffset": 0, "totalBytes": total}


def list_actions_runs(get, refs, belongs, page):
    runs = {}
    more = False
    for sha in refs:
        data = get(f"/actions/runs?head_sha={sha}&per_page={LIST_SIZE}&page={page}")
        more |= page * LIST_SIZE < data["total_count"]
        for run in data["workflow_runs"]:
            if belongs(run):
                runs[run["id"]] = {"runId": run["id"], "workflow": run["name"], "attempt": run["run_attempt"],
                                   "runHeadSha": run["head_sha"], "event": run["event"], "status": run["status"],
                                   "conclusion": run.get("conclusion"), "url": run["html_url"]}
    return {"runs": list(runs.values()), "nextPage": page + 1 if more else None}


def github_check_logs(get, window, token, args):
    number, head = args.get("number"), args.get("headSha")
    run_id, job_id, offset = (args.get(key) for key in ("runId", "jobId", "offset"))
    page = args.get("page", 1)
    if (type(number) is not int or not 1 <= number <= 2_147_483_647 or
            not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head) or
            any(key in args and (type(args[key]) is not int or not 1 <= args[key] <= 2**63 - 1)
                for key in ("runId", "jobId", "page")) or
            "offset" in args and (job_id is None or type(offset) is not int or not 0 <= offset < 2**63 - LOG_PAGE) or
            job_id is not None and "page" in args):
        raise ValueError("Supply a PR number and its headSha. Use page for lists and offset for a job log.")

    def current_pr():
        pr = get(f"/pulls/{number}")
        if pr["number"] != number or pr["head"]["sha"] != head:
            raise ValueError("The PR head changed. Read github_pull_request for its current headSha.")
        return pr

    def test_merge(pr):
        sha = pr.get("merge_commit_sha")
        if pr.get("state") == "open" and isinstance(sha, str) and sha != head and re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
        return None

    pr = current_pr()
    merge = test_merge(pr)
    refs = [head, merge] if merge else [head]

    def belongs(run):
        if run["repository"]["id"] != pr["base"]["repo"]["id"] or run["head_sha"] not in refs:
            return False
        links = run.get("pull_requests") or []
        if run["head_sha"] != head and run["event"] != "pull_request":
            return False
        return run["event"] != "pull_request" or not links or any(link["number"] == number for link in links)

    result = {"number": number, "headSha": head}
    if run_id is None and job_id is None:
        result.update(list_actions_runs(get, refs, belongs, page))
    else:
        if job_id is not None:
            job = get(f"/actions/jobs/{job_id}")
            if job["id"] != job_id or run_id is not None and job["run_id"] != run_id:
                raise ValueError("The job does not belong to the selected workflow run.")
            run_id = job["run_id"]
        run = get(f"/actions/runs/{run_id}")
        if run["id"] != run_id or not belongs(run):
            raise ValueError("This workflow run does not belong to the selected PR revision.")
        attempt = run["run_attempt"]
        result.update(runId=run_id, workflow=run["name"], attempt=attempt, runHeadSha=run["head_sha"], event=run["event"])
        if job_id is None:
            jobs = get(f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page={LIST_SIZE}&page={page}")
            result.update(jobs=[actions_job(job) for job in jobs["jobs"]],
                          nextPage=page + 1 if page * LIST_SIZE < jobs["total_count"] else None)
        else:
            if job["head_sha"] != run["head_sha"] or job["run_attempt"] != attempt:
                raise ValueError("This job is from a different commit or workflow attempt. List the current jobs.")
            result.update(actions_job(job))
            result.update(job_output(job, window, token, offset))
        if get(f"/actions/runs/{run_id}")["run_attempt"] != attempt:
            raise ValueError("GitHub started a new workflow attempt. List the current jobs.")
    latest_merge = test_merge(current_pr())
    if merge and latest_merge != merge and (
            result.get("runHeadSha") == merge or any(row["runHeadSha"] == merge for row in result.get("runs", []))):
        raise ValueError("GitHub updated the PR test merge revision. List its current workflow runs.")
    result["testMergeSha"] = latest_merge
    return result


DEPENDENCY_PULL_REQUESTS = """query($owner: String!, $repo: String!, $base: String!, $ref: String!, $after: String) {
  repository(owner: $owner, name: $repo) {
    id nameWithOwner ref(qualifiedName: $ref) { target { oid } }
    pullRequests(states: OPEN, baseRefName: $base, first: 50, after: $after) {
      nodes { number title url isDraft headRefName headRefOid baseRefName headRepository { id }
              author { __typename ... on Bot { databaseId } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


def dependency_pull_requests(graphql, config, cursor=None):
    if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 512):
        raise ValueError("Use the nextCursor from the previous dependency PR page.")
    base = config["baseBranch"]
    variables = {"owner": config["githubOwner"], "repo": config["githubRepo"], "base": base,
                 "ref": "refs/heads/" + base, "after": cursor}
    document = graphql(DEPENDENCY_PULL_REQUESTS, variables)
    repo = (document.get("data") or {}).get("repository") or {}
    if document.get("errors") or repo.get("nameWithOwner", "").casefold() != (variables["owner"] + "/" + variables["repo"]).casefold():
        raise ValueError("GitHub could not list dependency pull requests for the configured repository.")
    base_sha = ((repo.get("ref") or {}).get("target") or {}).get("oid")
    connection = repo.get("pullRequests") or {}
    page = connection.get("pageInfo") or {}
    if (not repo.get("id") or not isinstance(base_sha, str) or not git_reconciliation.SHA.fullmatch(base_sha)
            or not isinstance(connection.get("nodes"), list) or type(page.get("hasNextPage")) is not bool
            or (page["hasNextPage"] and (not isinstance(page.get("endCursor"), str)
                                         or not page["endCursor"] or page["endCursor"] == cursor))):
        raise ValueError("GitHub returned an incomplete dependency PR page.")
    rows = []
    for pr in connection["nodes"]:
        author = pr.get("author") or {}
        if (author.get("__typename") == "Bot" and author.get("databaseId") == git_reconciliation.DEPENDABOT_USER_ID
                and (pr.get("headRepository") or {}).get("id") == repo["id"] and pr["baseRefName"] == base
                and git_reconciliation.dependabot_ref(pr["headRefName"])):
            rows.append({"number": pr["number"], "title": pr["title"], "url": pr["url"], "draft": pr["isDraft"],
                         "headRef": pr["headRefName"], "headSha": pr["headRefOid"]})
    return {"repositoryId": repo["id"], "base": base, "baseSha": base_sha, "pullRequests": rows,
            "nextCursor": page["endCursor"] if page["hasNextPage"] else None}


def github_context(action, number, config, token, page=1, check_args=None):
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

    if action == "github_dependency_pull_requests":
        return dependency_pull_requests(graphql, config, (check_args or {}).get("cursor"))
    if action == "github_check_logs":
        def window(job_id, offset, size):
            return job_log_window(base, headers, job_id, offset, size)
        try:
            return github_check_logs(get, window, token, check_args)
        except RemoteStatus as exc:
            note = {401: "Check the configured GitHub token.", 403: "Check Actions read access and GitHub rate limits.",
                    404: "Check Actions read access and whether the run or log is still retained.",
                    410: "GitHub no longer retains this job log."}.get(exc.status, "Retry the GitHub Actions read.")
            raise ValueError(f"GitHub Actions returned HTTP {exc.status}. {note}") from None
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
            timeline = pr.get("timelineItems") or {}
            changes = timeline.get("nodes") or []
            if changes:
                event = changes[-1]
                result["reviewStateChange"] = {"draft": event["__typename"] == "ConvertToDraftEvent", "at": event["createdAt"],
                                               "actor": (event.get("actor") or {}).get("login")}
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
        result["checkLogs"] = {"tool": "github_check_logs", "number": number, "headSha": result["headSha"]}
        if result.get("baseSha"):
            result["source"] = {"tool": "github_pr_source", "number": number, "headSha": result["headSha"],
                                "baseSha": result["baseSha"]}
        try:
            head = result["headSha"]
            document = graphql(CHECK_DIAGNOSTICS, {"owner": config["githubOwner"], "repo": config["githubRepo"], "head": head})
            commit = document["data"]["repository"]["object"]
            if commit["oid"] != head:
                raise ValueError("Check diagnostics belong to a different commit.")
            checks = commit["statusCheckRollup"]["contexts"]
            result["failedChecks"] = [failed_check(item, config) for item in checks["nodes"] if item and
                                      (item.get("conclusion") or item.get("state") or "").lower() in FAILED]
            result["moreChecks"] = checks["pageInfo"]["hasNextPage"]
            if document.get("errors"):
                result["checkDiagnosticsUnavailable"] = True
        except (KeyError, TypeError, ValueError, OSError, http.client.HTTPException):
            result["checkDiagnosticsUnavailable"] = True
    return result


def failed_check(item, config):
    if "context" in item:
        return {"name": item["context"], "state": item["state"], "url": item["targetUrl"], "description": item["description"]}
    annotations = item.get("annotations") or {}
    result = {"name": item["name"], "state": item["conclusion"], "url": item["detailsUrl"],
              "annotations": [{"level": row["annotationLevel"], "path": row["path"], "message": row["message"][:1500]}
                              for row in annotations.get("nodes", []) if row],
              "moreAnnotations": (annotations.get("pageInfo") or {}).get("hasNextPage")}
    repo = re.escape(f"{config['githubOwner']}/{config['githubRepo']}")
    job = re.fullmatch(rf"https://github\.com/{repo}/actions/runs/([0-9]{{1,19}})/job/([0-9]{{1,19}})", item.get("detailsUrl") or "", re.I)
    if job:
        result.update(runId=int(job[1]), jobId=int(job[2]))
    return result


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
        elif action in {"github_merge_conflicts", "github_pr_source", "github_pr_diff_check"}:
            required = {"number", "headSha", "baseSha"}
            allowed = required if action == "github_pr_diff_check" else required | {"path", "side"}
            if action == "github_pr_source":
                allowed.add("offset")
            if not isinstance(args, dict) or not required <= set(args) <= allowed:
                raise ValueError("Supply the current PR number, head and base revisions.")
            token = (creds / "github").read_text().strip()
            result = git_reconciliation.preview(GitHub(token), token, git_reconciliation.publication_config(creds),
                                                request["workspace"], args, source=action == "github_pr_source",
                                                diff_check=action == "github_pr_diff_check")
        elif (action == "github_base_branch" and not args or
              action == "github_dependency_pull_requests" and isinstance(args, dict) and set(args) <= {"cursor"} or
              action in {"github_issue", "github_pull_request"} and {"number"} <= set(args) <= {"number", "page"} or
              action == "github_check_logs" and {"number", "headSha"} <= set(args) <= {"number", "headSha", "runId", "jobId", "page", "offset"}):
            result = github_context(action, args.get("number"), json.loads((creds / "config").read_text()),
                                    (creds / "github").read_text().strip(), args.get("page", 1), check_args=args)
        else:
            raise ValueError("Unsupported context request.")
        print(json.dumps({"result": result}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError, http.client.HTTPException) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ValueError) else "Context service unavailable."}), flush=True)
