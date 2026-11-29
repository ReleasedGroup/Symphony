"""Socket-activated, single-action host. The container receives no host credential."""
import fcntl
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import pwd
import socket
import struct
import secrets
import socketserver
import subprocess
import sys
import tempfile
import threading

PROFILE = "docs-install-heading-v1"
PROVIDER = '''model_provider = "isolated"
web_search = "disabled"
approval_policy = "never"
sandbox_mode = "read-only"
[sandbox_workspace_write]
network_access = false
[model_providers.isolated]
name = "Scoped model relay"
base_url = "http://127.0.0.1:18181/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
'''
# A loopback listener inside the networkless container can reach only the per-job
# Unix socket. The authenticated HTTPS connection is made outside the container.
RELAY = """const net=require('net');
const server=net.createServer(client=>{
 const upstream=net.connect('/bridge/model.sock');
 client.on('error',()=>upstream.destroy()); upstream.on('error',()=>client.destroy());
 client.pipe(upstream).pipe(client);
}); server.listen(18181,'127.0.0.1',()=>require('fs').writeFileSync('/tmp/relay-ready','1'));"""


class ModelRelay(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/responses" or not 0 < size <= 1048576 or self.server.remaining <= 0:
            self.send_error(403)
            return
        self.server.remaining -= 1
        payload = json.loads(self.rfile.read(size))
        if not isinstance(payload, dict) or any(payload.get(k) for k in ("conversation", "previous_response_id", "background")):
            self.send_error(403)
            return
        payload["tools"] = []
        payload["tool_choice"] = "none"
        payload["store"] = False
        upstream = http.client.HTTPSConnection("api.openai.com", timeout=45)
        try:
            upstream.request("POST", "/v1/responses", json.dumps(payload),
                             {"Authorization": "Bearer " + self.server.model_key,
                              "Content-Type": "application/json"})
            response = upstream.getresponse()
            if response.status != 200:
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", response.getheader("Content-Type", "text/event-stream"))
            self.end_headers()
            total = 0
            while data := response.readline(131073):
                total += len(data)
                if total > 4 * 1024 * 1024 or len(data) > 131072:
                    return
                if data.startswith(b"data:"):
                    raw = data[5:].strip()
                    if raw != b"[DONE]":
                        event = json.loads(raw)
                        kind = event.get("type", "")
                        if not kind.startswith(("response.created", "response.in_progress",
                                "response.completed", "response.failed", "response.output_item.",
                                "response.output_text.", "response.content_part.", "response.reasoning")):
                            return
                        items = event.get("response", {}).get("output", [])
                        if "item" in event:
                            items = [*items, event["item"]]
                        if any(item.get("type") not in {"reasoning", "message"} for item in items):
                            return
                elif data.strip() and not data.startswith((b"event:", b":")):
                    return
                self.wfile.write(data)
                self.wfile.flush()
        finally:
            upstream.close()


def serve(message, image, model_key):
    if not re.fullmatch(r"ghcr\.io/releasedgroup/symphony-marketplace@sha256:[0-9a-f]{64}", image) or not model_key:
        raise ValueError("invalid image or unavailable model credential")
    subprocess.run(["docker", "image", "inspect", image], stdout=subprocess.DEVNULL, check=True, timeout=10)
    if message == {"preflight": PROFILE}:
        return {"ready": PROFILE}
    if (set(message) != {"profile", "readme"} or message["profile"] != PROFILE
            or not isinstance(message["readme"], str) or len(message["readme"].encode()) > 262144
            or message["readme"].split("\n").count("## Instalation") != 1):
        raise ValueError("unsupported request")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bridge = root / "bridge"
        bridge.mkdir(mode=0o755)
        bridge.chmod(0o755)
        for name, data in (("README.md", message["readme"]), ("config.toml", PROVIDER), ("relay.cjs", RELAY)):
            (bridge / name).write_text(data)
            (bridge / name).chmod(0o444)
        name = "symphony-docs-" + secrets.token_hex(12)
        with socketserver.UnixStreamServer(str(bridge / "model.sock"), ModelRelay) as proxy:
            proxy.model_key, proxy.remaining = model_key, 12
            (bridge / "model.sock").chmod(0o666)  # root-only parent on host; private mount per worker
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            try:
                result = subprocess.run(["docker", "run", "--rm", "--name", name, "--pull=never",
                    "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--memory=512m", "--pids-limit=96", "--tmpfs", "/tmp", "--tmpfs", "/work:mode=1777",
                    "-v", str(bridge) + ":/bridge:ro", "-e", "CODEX_HOME=/home/symphony/.codex", "--entrypoint",
                    "/bin/sh", image, "-ec", """test "$(id -u)" != 0
cp /bridge/config.toml "$CODEX_HOME/config.toml"
cp /bridge/README.md /work/README.md
chmod u+w /work/README.md
node /bridge/relay.cjs &
for i in 1 2 3 4 5; do test ! -f /tmp/relay-ready || break; sleep 1; done
test -f /tmp/relay-ready
exec dotnet /opt/symphony-docs-worker/DocsHeadingWorker.dll docs-install-heading-v1"""],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=65)
                return json.loads(result.stdout)
            finally:
                subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
                proxy.shutdown()


if __name__ == "__main__":
    try:
        with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != pwd.getpwnam("symphony-docs").pw_uid:
                raise PermissionError("unauthorized socket peer")
        raw = sys.stdin.buffer.readline(2**21)
        if not raw.endswith(b"\n"):
            raise ValueError("incomplete request")
        credential_dir = Path(os.environ["CREDENTIALS_DIRECTORY"])
        image = json.loads((credential_dir / "config").read_text())["symphonyImage"]
        message = json.loads(raw)
        with open("/run/symphony-docs-isolation/active.lock", "a") as lock:
            if "preflight" not in message:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(json.dumps(serve(message, image, (credential_dir / "model").read_text().strip())))
    except Exception:
        print('{"error":"isolated worker unavailable"}')
        sys.exit(1)
