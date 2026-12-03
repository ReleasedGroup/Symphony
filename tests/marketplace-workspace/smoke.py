"""Host a private fixture socket and exercise the release image on a disposable Docker volume."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/azure-marketplace"))
import workspace_broker


def docker(*args, capture=False, data=None):
    return subprocess.run(["docker", *args], input=data, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def run(image):
    offline = ["run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    uid = int(docker(*offline, "--entrypoint", "/usr/bin/id", image, "-u", capture=True))
    assert uid != 0
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        volume = docker("volume", "create", capture=True).strip()
        stack.callback(docker, "volume", "rm", volume)
        codex = docker("volume", "create", capture=True).strip()
        stack.callback(docker, "volume", "rm", codex)
        state = ["--mount", f"type=volume,source={volume},target=/var/lib/symphony",
                 "--mount", f"type=volume,source={codex},target=/home/symphony/.codex"]
        docker(*offline, "--user", "0:0", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--read-only",
               *state, "--entrypoint", "/opt/symphony/marketplace-storage.sh", image, "--own-volumes")

        script = (ROOT / "deploy/azure-marketplace/bootstrap.sh").read_text()
        config = root / "config.toml"
        config.write_text(script.split("<<'CODEX_CONFIG'\n", 1)[1].split("\nCODEX_CONFIG\n", 1)[0])
        config.chmod(0o444)
        policy = root / "installed.md"
        settings = dict(githubOwner="example", githubRepo="fixture", baseBranch="main",
                        labels=["symphony-approved"], pollSeconds=600, maxAgents=5, maxTurns=20,
                        turnSeconds=3600, stallSeconds=300)
        policy.write_text(docker(*offline, "-i", image, "install", "--marketplace-workflow",
                                 capture=True, data=json.dumps(settings)))
        policy.chmod(0o444)
        socket_dir = root / "worker"
        socket_dir.mkdir(mode=0o711)
        socket_dir.chmod(0o711)
        socket_path = socket_dir / "broker.sock"
        feed_socket = root / "feed.sock"
        npm_socket = root / "npm.sock"
        for endpoint, host in ((feed_socket, "api.nuget.org"), (npm_socket, "registry.npmjs.org")):
            relay = subprocess.Popen(["systemd-socket-activate", "--listen=" + str(endpoint),
                                      "/lib/systemd/systemd-socket-proxyd", host + ":443"])
            stack.callback(relay.wait, timeout=10)
            stack.callback(relay.terminate)
            for _ in range(100):
                if endpoint.is_socket():
                    break
                if relay.poll() is not None:
                    raise RuntimeError(host + " fixture socket exited before startup.")
                time.sleep(0.05)
            endpoint.chmod(0o666)

        class Request(socketserver.StreamRequestHandler):
            def handle(self):
                _, peer_uid, _ = struct.unpack("3i", self.request.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                try:
                    if peer_uid != uid:
                        raise PermissionError("Unexpected fixture client.")
                    frame = self.rfile.readline(workspace_broker.MAX_FRAME + 1)
                    result = workspace_broker.execute(json.loads(frame), self.request, peer_uid, image, volume, feed_socket, npm_socket)
                    reply = {"result": result}
                except Exception as exc:
                    reply = {"error": str(exc)}
                self.wfile.write(json.dumps(reply).encode() + b"\n")

        with socketserver.ThreadingUnixStreamServer(str(socket_path), Request) as server:
            os.chown(socket_path, uid, -1)
            socket_path.chmod(0o600)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Install fixture inputs with known modes even for a private-umask checkout.
                verifier = root / "verify.py"
                verifier.write_bytes((Path(__file__).parent / "verify.py").read_bytes())
                verifier.chmod(0o444)
                browser_proof = root / "browser-proof.test.cjs"
                browser_proof.write_bytes((Path(__file__).parent / browser_proof.name).read_bytes())
                browser_proof.chmod(0o444)
                unattended = root / "verify-unattended.py"
                unattended.write_bytes((Path(__file__).parent / unattended.name).read_bytes())
                unattended.chmod(0o444)
                dashboard_verifier = root / "dashboard.py"
                dashboard_verifier.write_bytes((Path(__file__).parent / "verify-dashboard.py").read_bytes())
                dashboard_verifier.chmod(0o444)
                tools = root / "tools"
                tools.mkdir(mode=0o700)
                os.chown(tools, uid, -1)
                catalog = tools / "tool-catalog.json"
                catalog.write_bytes((ROOT / "deploy/azure-marketplace/tool-catalog.json").read_bytes())
                os.chown(catalog, uid, -1)
                catalog.chmod(0o600)
                # The offline account fixture answers the CLI's workspace-routing discovery.
                system_config = root / "fixture-system-config.toml"
                system_config.write_text('chatgpt_base_url = "http://127.0.0.1:18771/backend-api/"\n')
                system_config.chmod(0o444)
                extra = [*state, "-e", "CODEX_HOME=/home/symphony/.codex"]
                for source, target in ((system_config, "/etc/codex/config.toml"), (config, "/config/installed-codex.toml"), (policy, "/config/installed-WORKFLOW.md"),
                                       (dashboard_verifier, "/opt/fixture-dashboard.py"), (socket_dir, "/run/symphony-workspace"),
                                       (verifier, "/opt/fixture-verify.py"), (browser_proof, "/opt/browser-proof.test.cjs"), (unattended, "/opt/fixture-unattended.py")):
                    extra.extend(["--mount", f"type=bind,source={source},target={target},readonly"])
                extra.extend(["--mount", f"type=bind,source={tools},target=/config/tools"])
                docker(*offline, *extra, "--entrypoint", "/bin/sh", image, "-ec", """
/opt/symphony/marketplace-storage.sh --prepare-instance
python3 -I -B /opt/fixture-dashboard.py
revision=$(sha256sum "$CODEX_HOME/config.toml")
cd /var/lib/symphony/workspaces
git init -qb main repo
echo tracked > repo/diff-check.txt
git -C repo add diff-check.txt
git -C repo -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm fixture
git -C repo worktree add -qb issue-106 ../worktrees/issue-106
mkdir worktrees/sibling
echo sibling > worktrees/sibling/proof.txt
/opt/symphony/check-codex-worktree.sh /var/lib/symphony/workspaces/worktrees
cd worktrees/issue-106
python3 -I -B /opt/fixture-unattended.py
python3 -I -B /opt/fixture-verify.py --check-instance --check-nuget --check-playwright
test "$(cat ../sibling/proof.txt)" = sibling
test "$revision" = "$(sha256sum "$CODEX_HOME/config.toml")"
""")
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    run(sys.argv[1])
