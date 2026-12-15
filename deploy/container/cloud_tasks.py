"""Run the installed Codex Cloud CLI for saved targets. Each issue can inspect only its own submissions."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workspace_config import read_catalog
from workspace_policy import development_environments

TASK_URL = re.compile(r"https://chatgpt\.com/codex/tasks/([A-Za-z0-9_-]{1,160})")
MAX_DIFF = 32 * 1024
CLOUD_CLI = "/opt/symphony-cloud-cli/node_modules/.bin/codex"


def account_home(instance):
    root = instance / "symphony-chatgpt"
    active = root / "active.json"
    if root.is_symlink() or active.is_symlink():
        raise ValueError("Check the saved ChatGPT account configuration.")
    try:
        account = uuid.UUID(json.loads(active.read_text())["Id"])
    except FileNotFoundError:
        raise ValueError("Connect a ChatGPT account under Codex settings to use Codex Cloud.") from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("Reconnect the ChatGPT account under Codex settings.") from None
    home = root / account.hex
    auth = home / "auth.json"
    if home.is_symlink() or auth.is_symlink() or not auth.is_file():
        raise ValueError("Reconnect the ChatGPT account under Codex settings.")
    return home


def run_cli(home, args, prompt=None, limit=256 * 1024):
    # Cloud tasks inherit OpenAI's prepared environment. No checkout, deployment PAT or model key crosses here.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
                                            "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")
           if key in os.environ}
    env.update(CODEX_HOME=str(home), CODEX_CLOUD_TASKS_BASE_URL="https://chatgpt.com/backend-api")
    cli = [CLOUD_CLI, "-c", 'cli_auth_credentials_store="file"', "cloud", *args]
    try:
        process = subprocess.Popen(cli, cwd=Path(__file__).resolve().parent, env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        raise ValueError("The installed Codex CLI could not start.") from exc
    buffers = [bytearray(), bytearray()]
    def drain(stream, buffer, maximum):
        with stream:
            while chunk := stream.read(8192):
                buffer.extend(chunk[:max(0, maximum + 1 - len(buffer))])
    def feed():
        try:
            with process.stdin:
                if prompt:
                    process.stdin.write(prompt.encode())
        except BrokenPipeError:
            pass  # The CLI can reject authentication before reading the prompt.

    def stop():
        # The npm launcher starts a native CLI child that also owns the pipes.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    readers = [threading.Thread(target=drain, args=(stream, buffer, maximum))
               for stream, buffer, maximum in zip((process.stdout, process.stderr), buffers, (limit, 8192))]
    threads = [*readers, threading.Thread(target=feed)]
    for thread in threads:
        thread.start()
    try:
        process.wait(timeout=55)
    except subprocess.TimeoutExpired:
        stop()
        raise ValueError("Codex Cloud timed out. Refresh recent tasks before submitting again.") from None
    finally:
        if process.poll() is None:
            stop()
        for thread in threads:
            thread.join(timeout=2)
        if any(thread.is_alive() for thread in threads):
            stop()
            for thread in threads:
                thread.join()
    if process.returncode:
        diagnostic = buffers[1].decode(errors="replace").lower()
        if "not signed in" in diagnostic or "unauthorized" in diagnostic or "401" in diagnostic:
            raise ValueError("Reconnect the ChatGPT account under Codex settings.")
        if "not found" in diagnostic or "no cloud environments" in diagnostic or "ambiguous" in diagnostic:
            raise ValueError("Check the published environment ID or unique name and this ChatGPT account’s access.")
        raise ValueError("Codex Cloud could not complete the request. Check the environment, branch and account access.")
    return bytes(buffers[0][:limit]).decode(errors="replace"), len(buffers[0]) > limit


def tasks_for(home, target, invoke):
    text, truncated = invoke(home, ["list", "--env", target["environmentId"], "--limit", "10", "--json"])
    if truncated:
        raise ValueError("Codex Cloud returned an incomplete task list.")
    payload = json.loads(text)
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        raise ValueError("Codex Cloud returned an invalid task list.")
    tasks = []
    for row in payload["tasks"][:10]:
        if not isinstance(row, dict):
            continue
        url = row.get("url", "")
        if isinstance(url, str) and TASK_URL.fullmatch(url):
            tasks.append({"url": url, "title": str(row.get("title") or "Untitled task")[:240],
                          "status": str(row.get("status") or "unknown")[:40],
                          "updatedAt": row.get("updated_at") if isinstance(row.get("updated_at"), str) else None})
    return {"tasks": tasks}


def operate(request, *, issue=None, catalog=None, home=None, invoke=run_cli):
    if issue is not None and (not isinstance(issue, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", issue)):
        raise ValueError("Cloud delegation requires an assigned GitHub issue.")
    if not isinstance(request, dict):
        raise ValueError("Choose a saved cloud environment.")
    action = request.get("action")
    fields = {"list": {"target"}, "submit": {"target", "requestKey", "prompt"},
              "status": {"target", "requestKey"}, "diff": {"target", "requestKey"}}
    if not isinstance(action, str) or action not in fields or set(request) != fields[action] | {"action"}:
        raise ValueError("Invalid Codex Cloud request.")
    settings = development_environments(read_catalog() if catalog is None else catalog)
    target = next((row for row in settings.get("cloud", []) if row["id"] == request["target"]), None)
    if not target or (issue is not None and (not target["allowWorkers"] or action == "list")):
        raise ValueError("Choose a saved cloud environment enabled for this operation.")
    if home is None:
        home = account_home(Path(os.environ.get("SYMPHONY_INSTANCE_CODEX_HOME", "/home/symphony/.codex")))
    if action == "list":
        return tasks_for(home, target, invoke)
    key = request["requestKey"]
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", key):
        raise ValueError("Use a stable request key of 8 to 80 letters, digits, hyphens or underscores.")
    scope = (issue or "operator", target["id"], key)
    journal = home / "symphony-cloud-tasks.sqlite"
    if journal.is_symlink():
        raise ValueError("Invalid cloud task storage path.")
    db = sqlite3.connect(journal, timeout=10)
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS requests(scope TEXT, target TEXT, key TEXT, environment TEXT,
                      branch TEXT, digest TEXT, url TEXT, PRIMARY KEY(scope,target,key))""")
        prompt = request.get("prompt")
        if action == "submit" and (not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 16384):
            raise ValueError("Enter a task of up to 16 KiB.")
        digest = hashlib.sha256(prompt.encode()).hexdigest() if prompt is not None else None
        claimed = False
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT environment,branch,digest,url FROM requests WHERE scope=? AND target=? AND key=?", scope).fetchone()
            if row is None and action == "submit":
                db.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,NULL)", (*scope, target["environmentId"], target["branch"], digest))
                claimed = True
            elif row is None or row[:2] != (target["environmentId"], target["branch"]):
                raise ValueError("This task does not belong to the selected environment and branch.")
            elif digest is not None and row[2] != digest:
                raise ValueError("This request key already belongs to a different task.")
        if claimed:
            # Reserve before the remote mutation. A disconnect or lost response cannot submit the same task twice.
            text, _ = invoke(home, ["exec", "--env", target["environmentId"], "--branch", target["branch"], "-"], prompt)
            url = text.strip()
            if not TASK_URL.fullmatch(url):
                raise ValueError("Submission outcome is unknown. Check recent cloud tasks before starting another.")
            with db:
                db.execute("UPDATE requests SET url=? WHERE scope=? AND target=? AND key=?", (url, *scope))
        else:
            url = row[3]
        if not url:
            raise ValueError("This submission is in progress or its outcome is unknown. Refresh recent cloud tasks.")
        result = {"url": url, "requestKey": key}
        if action in {"status", "diff"}:
            task_id = TASK_URL.fullmatch(url).group(1)
            result["text"], result["truncated"] = invoke(home, [action, task_id], limit=MAX_DIFF)
        return result
    finally:
        db.close()


if __name__ == "__main__":
    try:
        result = {"result": operate(json.load(sys.stdin))}
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        result = {"error": str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError)
                  else "The cloud environment or task service is unavailable."}
    print(json.dumps(result))
