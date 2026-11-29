"""Run one fixed operation in a disposable container scoped to an assigned worktree."""
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import socket
import struct
import subprocess
import sys
import time

DATA_VOLUME = "symphony-marketplace-data"
SOCKET = "/run/symphony-workspace/broker.sock"
SDK_IMAGE = "mcr.microsoft.com/dotnet/sdk@sha256:8c6edfb26c85153f236d26efebd9ad349aec403583f343f201ee67838b23658d"
MAX_FRAME = 2 * 1024 * 1024
FILES = {"list_directory", "read_file", "write_file", "delete_file", "make_directory"}
CHECKS = {
    "dotnet_build": ["dotnet", "build", "--nologo", "-p:RestoreIgnoreFailedSources=true"],
    "dotnet_test": ["dotnet", "test", "--nologo", "-p:RestoreIgnoreFailedSources=true"],
    "npm_test": ["npm", "--offline", "--ignore-scripts", "test"],
    "node_test": ["node", "--test"],
    "python_unittest": ["python3", "-B", "-m", "unittest", "discover", "-v"],
}
CHECK_SCRIPT = """set -eu
umask 077
mkdir -p /tmp/home /tmp/source
cp -RP /work/. /tmp/source/
cd /tmp/source
exec "$@"
"""


def assigned_subpath(root, key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", key) or key in {".", ".."}:
        raise ValueError("Invalid issue worktree identifier.")
    relative = Path("workspaces", "worktrees", key)
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("An existing, physical issue worktree is required.")
    return relative.as_posix()


def run_container(command, name, data, peer, seconds, limit):
    deadline = time.monotonic() + seconds
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = bytearray()
    truncated = False
    try:
        # Use nonblocking pipes so a canceled request or slow image pull cannot hold a worker.
        with selectors.DefaultSelector() as events:
            events.register(peer, selectors.EVENT_READ, "client")
            events.register(process.stdout, selectors.EVENT_READ, "output")
            if data:
                os.set_blocking(process.stdin.fileno(), False)
                events.register(process.stdin, selectors.EVENT_WRITE, "input")
            else:
                process.stdin.close()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Workspace operation timed out.")
                for key, _ in events.select(remaining):
                    if key.data == "client":
                        raise ConnectionError("Workspace client disconnected.")
                    if key.data == "input":
                        count = os.write(process.stdin.fileno(), data[:65536])
                        data = data[count:]
                        if not data:
                            events.unregister(process.stdin)
                            process.stdin.close()
                        continue
                    chunk = os.read(process.stdout.fileno(), 32768)
                    if not chunk:
                        return process.wait(timeout=max(1, remaining)), bytes(output), truncated
                    available = limit - len(output)
                    output.extend(chunk[:available])
                    truncated |= len(chunk) > available
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()
        process.stdin.close()
        # Also kills test descendants when a lease is canceled or the client disconnects.
        subprocess.run(["docker", "rm", "-fv", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=12, check=False)


def execute(request, peer, uid, image, volume=DATA_VOLUME):
    if not isinstance(request, dict) or set(request) != {"workspace", "action", "arguments"}:
        raise ValueError("Invalid workspace request.")
    action, args = request["action"], request["arguments"]
    if not isinstance(args, dict) or action not in FILES | {"run_check"}:
        raise ValueError("Unsupported workspace operation.")
    check = action == "run_check"
    check_name = args.get("check")
    if check and (set(args) != {"check"} or check_name not in CHECKS):
        raise ValueError("Unsupported workspace check.")
    root = Path(subprocess.check_output(["docker", "volume", "inspect", "--format",
                "{{.Mountpoint}}", volume], text=True, timeout=10).strip())
    subpath = assigned_subpath(root, request["workspace"])
    # Docker resolves and pins the volume subpath. The worker never mounts the app data volume root.
    mount = f"type=volume,source={volume},target=/work,volume-subpath={subpath},volume-nocopy"
    if check or action in {"read_file", "list_directory"}:
        mount += ",readonly"
    sdk = check and check_name.startswith("dotnet_")
    name = "symphony-workspace-" + secrets.token_hex(12)
    command = ["docker", "run", "--name", name, "--rm", "-i", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
               "--user", f"{uid}:{uid}", "--pids-limit", "128", "--cpus", "1",
               "--memory", "1g" if check else "128m", "--tmpfs", "/tmp:nosuid,nodev,size=384m",
               "--mount", mount, "--pull", "missing" if sdk else "never"]
    if check:
        command += ["-e", "HOME=/tmp/home", "-e", "DOTNET_CLI_HOME=/tmp/home",
                    "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1", "--entrypoint", "/bin/sh",
                    SDK_IMAGE if sdk else image, "-ec", CHECK_SCRIPT, "check", *CHECKS[check_name]]
        code, output, truncated = run_container(command, name, b"", peer, 240, 32768)
        return {"exitCode": code, "output": output.decode("utf-8", errors="replace"), "truncated": truncated}
    command += ["--entrypoint", "/usr/bin/python3", image, "-I", "-B", "/opt/symphony/workspace-files.py"]
    code, output, truncated = run_container(command, name, json.dumps(request).encode(), peer, 40, MAX_FRAME)
    if code or truncated:
        raise RuntimeError("Isolated workspace file worker failed.")
    response = json.loads(output)
    if "error" in response:
        raise ValueError(response["error"])
    return response["result"]


def main():
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if not uid or uid != os.stat(SOCKET).st_uid:
            raise PermissionError("Unauthorized workspace client.")
        peer.settimeout(10)
        with peer.makefile("rb") as stream:
            frame = stream.readline(MAX_FRAME + 1)
        if not frame.endswith(b"\n") or len(frame) > MAX_FRAME:
            raise ValueError("Invalid workspace request frame.")
        public_config = Path(os.environ["CREDENTIALS_DIRECTORY"], "config")
        image = json.loads(public_config.read_text())["symphonyImage"]
        print(json.dumps({"result": execute(json.loads(frame), peer, uid, image)}), flush=True)


if __name__ == "__main__":
    def stop(_signal, _frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except (TypeError, ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, TimeoutError)) else "Isolated workspace worker unavailable."
        print(json.dumps({"error": message}), flush=True)
