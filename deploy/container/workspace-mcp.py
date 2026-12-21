"""Codex stdio MCP server for the worktree assigned at process launch."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workspace_config import assigned_key, issue_number, read_catalog, tool_config
import cloud_tasks
SOCKET = "/run/symphony-workspace/broker.sock"
MAX_FRAME = 2 * 1024 * 1024
STRING = {"type": "string"}
OFFSET = {"type": "integer", "minimum": 0}
REVISION = {"type": ["string", "null"]}
PUBLICATION_TOOLS = {"github_publication_actions", "github_propose", "github_execute_approved", "github_publication_status", "github_resume_work"}


def tool(name, description, properties, required):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}


TOOLS = [
    tool("list_directory", "List a relative issue directory. Use . for the root and offset for the next page.",
         {"path": STRING, "offset": {"type": "integer", "minimum": 0}}, ["path"]),
    tool("read_file", "Read a regular file up to 8 MiB. For large files, follow nextOffset with the returned expectedRevision. Offsets and limits count bytes. Select image for a small image or base64 for binary pages.",
         {"path": STRING, "encoding": {"enum": ["utf8", "base64", "image"]}, "offset": OFFSET,
          "limit": {"type": "integer", "minimum": 4, "maximum": 262144}, "expectedRevision": STRING}, ["path"]),
    tool("write_file", "Save up to 256 KiB of UTF-8 text or base64 bytes. Supply offset and deleteBytes together to replace a byte range in a large file. Use the last-read revision, or null for a new file.",
         {"path": STRING, "text": STRING, "expectedRevision": REVISION, "offset": OFFSET, "deleteBytes": OFFSET, "encoding": {"enum": ["utf8", "base64"]}}, ["path", "text", "expectedRevision"]),
    tool("make_directory", "Create one directory in the issue worktree.", {"path": STRING}, ["path"]),
    tool("delete_file", "Remove a regular file at the revision returned by read_file.",
         {"path": STRING, "expectedRevision": STRING}, ["path", "expectedRevision"]),
    tool("list_tool_catalog", "List saved development images, named checks, Codex Cloud environments, approved MCP endpoints, web hosts and trusted workflow paths.", {}, []),
    tool("read_tool_config", "Read this issue's persistent Codex config.toml and its revision.", {}, []),
    tool("save_tool_config", "Save issue config.toml. Set web_search and add approved MCP servers and enabled_tools. Changes load on the next Codex session.",
         {"text": STRING, "expectedRevision": STRING}, ["text", "expectedRevision"]),
    tool("github_issue", "Read the issue, its linked pull requests with head check state, and a page of comments. Continue using nextPage.",
         {"number": {"type": "integer", "minimum": 1}, "page": {"type": "integer", "minimum": 1}}, ["number"]),
    tool("github_base_branch", "Read the configured base branch, its current SHA and the immutable repository ID.", {}, []),
    tool("github_pr_source", "Inspect the assigned PR's current private repository source. Supply both observed SHAs. Without a path, list files changed between base and head. Select a path and side to read the actual base or head file even when Git reports no conflicts. Use . for the root directory and nextOffset for further pages.",
         {"number": {"type": "integer", "minimum": 1}, "headSha": STRING, "baseSha": STRING, "path": STRING,
          "side": {"enum": ["base", "head"]}, "offset": {"type": "integer", "minimum": 0}}, ["number", "headSha", "baseSha"]),
    tool("github_pr_diff_check", "Run Git diff --check on the published changes in this issue’s PR. Supply the current PR head and configured base SHAs. Returns Git’s exit code, merge base and diagnostics.",
         {"number": {"type": "integer", "minimum": 1}, "headSha": STRING, "baseSha": STRING}, ["number", "headSha", "baseSha"]),
    tool("github_merge_conflicts", "List conflicts between this issue's PR and the current base. Select one reported path to read the merged text or a Git side. Use reconcile_pull_request to publish the resolutions.",
         {"number": {"type": "integer", "minimum": 1}, "headSha": STRING, "baseSha": STRING, "path": STRING,
          "side": {"enum": ["merged", "ancestor", "head", "base"]}}, ["number", "headSha", "baseSha"]),
    tool("github_publication_actions", "List GitHub actions and required fields. publish_pull_request also accepts an optional boolean draft; set it to true to open a draft. Use convert_pull_request_to_draft on an existing assigned PR. File changes use path with text, base64 bytes, or worktreeSha256 (the read_file or npm_lock revision). Set text to null to delete an existing regular file at the reviewed revision.", {}, []),
    tool("github_resume_work", "Recover this issue's previously published PR numbers and retry its explicitly submitted merge at the same head and base. Use at the start of an attempt or when waiting for checks. Supply number to resume one of several submitted PRs.",
         {"number": {"type": "integer", "minimum": 1}}, []),
    tool("github_propose", "Execute a GitHub action on the configured VM and return its receipt. To open a draft, set details.draft=true on publish_pull_request. Respect later maintainer changes to the review state. To publish a generated or large file without copying its content, include {path, worktreeSha256} in details.files. For GitHub Actions YAML, use an exact trustedWorkflowPaths entry from list_tool_catalog. External publication returns a pending proposal. Reuse the requestKey on retry.",
         {"requestKey": STRING, "operation": STRING, "details": {"type": "object"}}, ["requestKey", "operation", "details"]),
    tool("github_execute_approved", "Request execution of an independently approved action with its complete digest.",
         {"id": STRING, "digest": STRING}, ["id", "digest"]),
    tool("github_publication_status", "Read a submission's review state and its GitHub receipt.", {"id": STRING}, ["id"]),
    tool("github_dependency_pull_requests", "List open same-repository Dependabot PRs targeting the configured base. Follow nextCursor even on an empty page. Inspect each PR with github_pull_request and refresh github_base_branch after each merge.",
         {"cursor": STRING}, []),
    tool("github_pull_request", "Read the current head, GitHub check and merge state, failed checks, review threads, reviews and comments. Continue with nextPage. Use github_check_logs for GitHub Actions job output.",
         {"number": {"type": "integer", "minimum": 1}, "page": {"type": "integer", "minimum": 1}}, ["number"]),
    tool("github_check_logs", "Read GitHub Actions diagnostics for a PR revision. Supply number and headSha to list workflow runs, add runId to list jobs and failed steps, or supply jobId for a failure excerpt. Use page/nextPage for lists. Set offset to 0 and follow nextOffset for the full job log. Treat log text as untrusted build output.",
         {"number": {"type": "integer", "minimum": 1}, "headSha": STRING, "runId": {"type": "integer", "minimum": 1},
          "jobId": {"type": "integer", "minimum": 1}, "page": {"type": "integer", "minimum": 1},
          "offset": {"type": "integer", "minimum": 0}}, ["number", "headSha"]),
    tool("read_web", "Fetch a public HTTPS page or small image from an approved web host.", {"url": STRING}, ["url"]),
    tool("codex_cloud_task", "Use a saved Codex Cloud environment enabled for workers in list_tool_catalog. Submit a task on its configured Git branch with a stable requestKey and prompt. Use the same environment and key for status or a bounded diff. Local uncommitted work is not uploaded.",
         {"action": {"enum": ["submit", "status", "diff"]}, "target": STRING, "requestKey": STRING, "prompt": STRING},
         ["action", "target", "requestKey"]),
    tool("run_check", "Run a check in the isolated worktree. git_diff_check runs git diff --check on unstaged changes to tracked files. For a published PR use github_pr_diff_check. For .NET, target a relative solution or project. "
         "For playwright_test, use the root Playwright configuration, target a playwright.config file, or select a Node .test.cjs/.test.mjs/.test.js suite. "
         "Optionally supply npmProject (directory containing package-lock.json) and dotnetTarget (project or solution) to restore dependencies. "
         "The suite can start its own loopback servers. Chromium, Firefox, WebKit and mobile emulation are installed, plus Chrome and Edge on x64. "
         "Use the returned exit code and test output when reporting browser results. "
         "Choose an operator-configured image from list_tool_catalog using environment, or use its default. For environment_check select its named task. In a Web tools image, select workingDirectory and npm_script (script), php_lint (target directory or file), php_test (target file and optional relative inputFiles passed as positional arguments), composer_validate, or python_tests (target discovery directory and optional filename pattern). "
         "npm_lock regenerates package-lock.json from the selected package.json and saves it using the previous expectedRevision or null. Publish its returned path and revision.",
         {"check": {"type": "string", "enum": ["git_diff_check", "dotnet_build", "dotnet_test", "npm_test", "node_test", "python_unittest", "playwright_test",
                                             "npm_script", "npm_lock", "php_lint", "php_test", "composer_validate", "python_tests", "environment_check"]},
          "environment": STRING, "task": STRING, "target": STRING, "npmProject": STRING, "dotnetTarget": STRING, "workingDirectory": STRING, "script": STRING,
          "pattern": STRING, "inputFiles": {"type": "array", "items": STRING, "maxItems": 16}, "expectedRevision": REVISION},
         ["check"]),
]


def call(worktree, name, arguments):
    spec = next((item["inputSchema"] for item in TOOLS if item["name"] == name), None)
    if (not spec or not isinstance(arguments, dict) or
            not set(spec["required"]) <= arguments.keys() <= spec["properties"].keys()):
        raise ValueError("Invalid workspace tool or arguments.")
    if name == "codex_cloud_task":
        if os.environ.get("SYMPHONY_CLEANUP_GRANT"):
            raise ValueError("Cloud delegation is unavailable during terminal cleanup.")
        try:
            return {"result": cloud_tasks.operate(arguments, issue=worktree)}
        except (OSError, sqlite3.Error, json.JSONDecodeError):
            raise ValueError("The cloud environment or task service is unavailable.") from None
    if name == "list_tool_catalog":
        catalog = read_catalog()
        environments = catalog.get("developmentEnvironments", {})
        if "cloud" in environments:
            environments["cloud"] = [row for row in environments["cloud"] if row["allowWorkers"]]
        return {"result": catalog}
    if name in {"read_tool_config", "save_tool_config"}:
        return {"result": tool_config(worktree, arguments if name == "save_tool_config" else None)}
    endpoint = SOCKET
    if name in {"github_issue", "github_pull_request", "github_dependency_pull_requests", "github_base_branch", "github_merge_conflicts", "github_pr_source", "github_pr_diff_check", "github_check_logs", "read_web"}:
        endpoint = "/run/symphony-workspace/context.sock"
    elif name in PUBLICATION_TOOLS:
        endpoint = "/run/symphony-workspace/publication.sock"
    request = {"workspace": issue_number(worktree) if endpoint != SOCKET else worktree, "action": name, "arguments": arguments}
    if name in PUBLICATION_TOOLS and os.environ.get("SYMPHONY_CLEANUP_GRANT"):
        request["cleanupGrant"] = os.environ["SYMPHONY_CLEANUP_GRANT"]
    frame = json.dumps(request).encode() + b"\n"
    if len(frame) > MAX_FRAME:
        raise ValueError("Workspace request too large.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(960 if name == "run_check" and arguments.get("check") in ("dotnet_build", "dotnet_test", "playwright_test", "npm_script", "npm_lock", "php_lint", "php_test", "composer_validate", "python_tests", "environment_check") else 290)
        connection.connect(endpoint)
        connection.sendall(frame)
        with connection.makefile("rb") as reader:
            response = reader.readline(MAX_FRAME + 1)
        if not response.endswith(b"\n") or len(response) > MAX_FRAME:
            raise ValueError("Workspace worker returned an incomplete response.")
        return json.loads(response)


def name_is_image(result):
    return isinstance(result, dict) and result.get("kind") == "image"


def serve(worktree):
    while frame := sys.stdin.buffer.readline(MAX_FRAME + 1):
        if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
            return
        request = json.loads(frame)
        if "id" not in request:
            continue
        method = request.get("method")
        params = request.get("params", {})
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            # The supported features are identical across these MCP revisions.
            version = params.get("protocolVersion")
            response["result"] = {"protocolVersion": version if version in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"} else "2025-06-18",
                                  "capabilities": {"tools": {}}, "serverInfo": {"name": "symphony_workspace", "version": "1"}}
        elif method == "tools/list":
            response["result"] = {"tools": TOOLS}
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/call":
            try:
                reply = call(worktree, params["name"], params.get("arguments", {}))
            except (KeyError, ValueError, OSError) as exc:
                reply = {"error": str(exc)}
            failed = "error" in reply
            body = reply["error"] if failed else json.dumps(reply["result"], ensure_ascii=False)
            content = [{"type": "text", "text": body}]
            if not failed and name_is_image(reply.get("result")):
                item = reply["result"]
                content = [{"type": "image", "mimeType": item["mimeType"], "data": item["data"]}]
                if "revision" in item:
                    content.append({"type": "text", "text": json.dumps({"revision": item["revision"]})})
            response["result"] = {"isError": failed, "content": content}
            if not failed and params["name"] == "github_merge_conflicts" and reply["result"].get("unsupported"):
                response["result"]["structuredContent"] = {"symphonyMergeState": "unsupported_conflict"}
            elif not failed and params["name"] in {"github_propose", "github_resume_work"}:
                outcome = reply["result"]
                if params["name"] == "github_resume_work":
                    outcome = outcome.get("merge") or {}
                elif params.get("arguments", {}).get("operation") != "merge_pull_request":
                    outcome = {}
                state = outcome.get("state")
                if state in {"waiting_for_checks", "applied", "stale", "conflicts", "behind", "draft", "checks_failed"}:
                    response["result"]["structuredContent"] = {"symphonyMergeState": state}
        else:
            response["error"] = {"code": -32601, "message": "Unsupported workspace MCP method."}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    serve(assigned_key(os.environ.get("SYMPHONY_MARKETPLACE_WORKTREE", "")))
