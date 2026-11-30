"""Run a model-initiated workspace write and read through the installed Codex app-server."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading


FILE = "unattended-proof.txt"
TEXT = "Written by an unattended Codex turn.\n"


class ModelFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for item in request.get("input", []):
            if item.get("type") == "function_call_output":
                self.server.outputs[item["call_id"]] = json.dumps(item["output"])

        self.server.calls += 1
        index = self.server.calls
        if index <= 2:
            tool = "write_file" if index == 1 else "read_file"
            args = {"path": FILE}
            if index == 1:
                args.update(text=TEXT, expectedRevision=None)
            item = {"type": "function_call", "call_id": tool, "namespace": "mcp__symphony_workspace",
                    "name": tool, "arguments": json.dumps(args)}
        else:
            item = {"type": "message", "id": "msg_done", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Finished.", "annotations": []}]}
        response = {"id": f"resp_{index}"}
        events = [{"type": "response.created", "response": response},
                  {"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": {**response, "status": "completed", "output": [],
                   "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}]
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def verify():
    assert not Path(FILE).exists(), "Run the probe in a disposable issue worktree."
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelFixture) as model, tempfile.TemporaryDirectory() as home:
        model.calls, model.outputs = 0, {}
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        # An existing installation can have a workspace MCP without an explicit tool approval mode.
        # Redirect only the model traffic to loopback and exercise the normal worker launcher.
        config = Path(home) / "config.toml"
        config.write_text(f'''model_provider = "fixture"
model = "gpt-6.2-sol"
approval_policy = "never"
web_search = "disabled"
[mcp_servers.symphony_workspace]
command = "/usr/bin/python3"
args = ["-I", "-B", "/opt/symphony/workspace-mcp.py"]
env_vars = ["SYMPHONY_MARKETPLACE_WORKTREE"]
required = true
[model_providers.fixture]
name = "Local Responses fixture"
base_url = "http://127.0.0.1:{model.server_port}/v1"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = false
''')
        env = {k: v for k, v in os.environ.items() if k not in {"OPENAI_API_KEY", "GITHUB_TOKEN", "MARKETPLACE_LEASE_KEY"}}
        env.update(CODEX_HOME=home, SYMPHONY_CODEX_BASELINE=str(config))
        proc = subprocess.Popen(["/opt/symphony/marketplace-codex", "app-server"], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        def send(message):
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
        def read_until(matches):
            for line in proc.stdout:
                message = json.loads(line)
                if "id" in message and "method" in message:
                    raise RuntimeError(f"Codex requested interaction: {message['method']}")
                if "error" in message:
                    raise RuntimeError(f"Codex protocol error: {message['error'].get('message')}")
                if matches(message):
                    return message
            raise RuntimeError("Codex stopped during the unattended turn.")
        def rpc(identifier, method, params):
            send({"id": identifier, "method": method, "params": params})
            return read_until(lambda msg: msg.get("id") == identifier)["result"]
        try:
            rpc(1, "initialize", {"clientInfo": {"name": "unattended-test", "version": "1"},
                                  "capabilities": {"experimentalApi": True}})
            send({"method": "initialized", "params": {}})
            started = rpc(2, "thread/start", {"cwd": os.getcwd(), "ephemeral": True,
                                             "sandbox": "workspace-write", "approvalPolicy": "never"})
            rpc(3, "turn/start", {"threadId": started["thread"]["id"], "approvalPolicy": "never",
                                  "input": [{"type": "text", "text": "Write and read the fixture file."}]})
            turn = read_until(lambda msg: msg.get("method") == "turn/completed")["params"]["turn"]
            assert turn["status"] == "completed", turn["status"]
            revision = hashlib.sha256(TEXT.encode()).hexdigest()
            for tool in ("write_file", "read_file"):
                actual = model.outputs.get(tool, "")
                assert revision in actual, f"{tool} did not return the file revision: {actual[:250]}"
            assert Path(FILE).read_text() == TEXT
            print("Model-initiated workspace write and read completed without an approval request.")
        finally:
            proc.stdin.close()
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            model.shutdown()
            thread.join()


if __name__ == "__main__":
    def expired(*_):
        raise TimeoutError("Unattended Codex turn timed out.")
    signal.signal(signal.SIGALRM, expired)
    signal.alarm(120)
    verify()
