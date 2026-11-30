"""Prove the pinned Codex app-server can edit the assigned directory without a model call."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def verify():
    process = subprocess.Popen(["/opt/symphony/marketplace-codex", "app-server"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        def call(identifier, method, params):
            process.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                response = json.loads(line)
                if response.get("id") == identifier:
                    if "error" in response:
                        raise RuntimeError(f"{method} failed: {response['error']}")
                    return response["result"]
            raise RuntimeError("Codex app-server stopped during the workspace check.")

        call(1, "initialize", {"clientInfo": {"name": "symphony-workspace-check", "version": "1"},
                               "capabilities": {"experimentalApi": True}})
        process.stdin.write('{"method":"initialized","params":{}}\n')
        process.stdin.flush()
        config = call(2, "config/read", {"includeLayers": False})["config"]
        if config["mcp_servers"]["symphony_workspace"].get("default_tools_approval_mode") != "approve":
            raise RuntimeError("The installed workspace MCP must allow unattended tool calls.")
        if os.environ.get("SYMPHONY_CODEX_CHATGPT") == "1":
            account = call(12, "account/read", {"refreshToken": False})
            if (account.get("account") or {}).get("type") != "chatgpt":
                raise RuntimeError("Codex did not load the selected ChatGPT account.")
        thread = call(3, "thread/start", {"cwd": os.getcwd(), "ephemeral": True,
                                          "sandbox": "workspace-write", "approvalPolicy": "never"})
        def workspace(identifier, tool, args):
            return call(identifier, "mcpServer/tool/call", {"server": "symphony_workspace",
                        "threadId": thread["thread"]["id"], "tool": tool, "arguments": args})

        write = workspace(4, "write_file", {"path": "probe.txt", "text": "ready\n", "expectedRevision": None})
        if write.get("isError") or Path("probe.txt").read_text() != "ready\n":
            raise RuntimeError(f"Codex workspace write failed: {write['content']}")
        read = workspace(5, "read_file", {"path": "probe.txt"})
        if read.get("isError") or json.loads(read["content"][0]["text"])["text"] != "ready\n":
            raise RuntimeError("Codex could not read the new worktree file.")
        for identifier, path in enumerate(("../outside.txt", ".git"), start=6):
            rejection = workspace(identifier, "write_file", {"path": path, "text": "invalid", "expectedRevision": None})
            if not rejection.get("isError"):
                raise RuntimeError("The worker accepted an out-of-scope path.")
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        except ProcessLookupError:
            process.wait()


if __name__ == "__main__":
    def timeout(_number, _frame):
        raise TimeoutError("Codex workspace preflight timed out.")
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(90)
    try:
        verify()
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        sys.exit(str(exc))
