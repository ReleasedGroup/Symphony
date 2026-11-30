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
NUGET_SOCKET = "/run/symphony-nuget/feed.sock"
DOTNET_CHECK_SECONDS = 900
DOTNET_CHECKS = {"dotnet_build": "build", "dotnet_test": "test"}
MAX_FRAME = 2 * 1024 * 1024
FILES = {"list_directory", "read_file", "write_file", "delete_file", "make_directory"}
CHECKS = {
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
    tail = bytearray()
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
                        if truncated and tail:
                            marker = b"\n... output truncated ...\n"
                            output = output[:limit - len(marker) - len(tail)] + marker + tail
                        return process.wait(timeout=max(1, remaining)), bytes(output), truncated
                    available = limit - len(output)
                    output.extend(chunk[:available])
                    truncated |= len(chunk) > available
                    if limit == 32768:
                        tail.extend(chunk)
                        del tail[:-limit // 2]
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdout.close()
        process.stdin.close()
        # Also kills test descendants when a lease is canceled or the client disconnects.
        subprocess.run(["docker", "rm", "-fv", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=12, check=False)


def dotnet_check(check, target, peer, uid, image, mount, feed_socket):
    # Docker seeds the empty volume with private, worker-owned source and home directories.
    scratch = "symphony-check-" + secrets.token_hex(12)
    deadline = time.monotonic() + DOTNET_CHECK_SECONDS
    subprocess.run(["docker", "volume", "create", scratch], check=True, stdout=subprocess.DEVNULL, timeout=12)
    try:
        for phase in ("restore", DOTNET_CHECKS[check]):
            name = scratch + "-" + phase
            command = ["docker", "run", "--name", name, "--rm", "-i", "--network", "none", "--read-only",
                       "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
                       "--user", f"{uid}:{uid}", "--pids-limit", "256", "--cpus", "2", "--memory", "3g",
                       "--tmpfs", "/tmp:nosuid,nodev,size=128m", "--pull", "never",
                       "--mount", f"type=volume,source={scratch},target=/opt/symphony-check",
                       "--workdir", "/opt/symphony-check/source", "-e", "HOME=/opt/symphony-check/home",
                       "-e", "DOTNET_CLI_HOME=/opt/symphony-check/home", "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1",
                       "-e", "DOTNET_NOLOGO=1", "-e", "NUGET_PACKAGES=/opt/symphony-check/home/.nuget/packages",
                       "-e", "TMPDIR=/opt/symphony-check/home/tmp"]
            if phase == "restore":
                command += ["--mount", mount, "--mount", f"type=bind,source={feed_socket},target=/run/symphony-nuget.sock,readonly",
                            "--add-host", "api.nuget.org:127.0.0.1", "--sysctl", "net.ipv4.ip_unprivileged_port_start=443",
                            "-e", "NO_PROXY=api.nuget.org,localhost,127.0.0.1", "-e", "no_proxy=api.nuget.org,localhost,127.0.0.1",
                            "-e", "NUGET_ENHANCED_MAX_NETWORK_TRY_COUNT=3", "-e", "NUGET_ENHANCED_NETWORK_RETRY_DELAY_MILLISECONDS=1000"]
            command += ["--entrypoint", "/usr/bin/node", image, "/opt/symphony/dotnet-check.cjs", phase]
            if target is not None:
                command.append(target)
            try:
                code, output, truncated = run_container(command, name, b"", peer, deadline - time.monotonic(), 32768)
            except TimeoutError:
                return {"exitCode": 124, "phase": phase, "output": f"The {phase} phase reached the {DOTNET_CHECK_SECONDS}s check deadline.", "truncated": False}
            if code or phase != "restore":
                return {"exitCode": code, "phase": phase, "output": output.decode("utf-8", errors="replace"), "truncated": truncated}
    finally:
        subprocess.run(["docker", "volume", "rm", scratch], stdout=subprocess.DEVNULL, check=True, timeout=12)


def check_target(args):
    if set(args) - {"check", "target"}:
        raise ValueError("Unsupported .NET check arguments.")
    if "target" not in args:
        return None
    target = args["target"]
    if isinstance(target, str):
        target = target.removeprefix("./")
        if (re.fullmatch(r"[^\x00-\x1f\\]{1,1024}", target)
                and all(part not in {"", ".", ".."} for part in target.split("/"))
                and Path(target).suffix.lower() in {".sln", ".slnx", ".csproj", ".fsproj", ".vbproj"}):
            return target
    raise ValueError("Choose a relative .NET project or solution in the assigned worktree.")


def execute(request, peer, uid, image, volume=DATA_VOLUME, feed_socket=NUGET_SOCKET):
    if not isinstance(request, dict) or set(request) != {"workspace", "action", "arguments"}:
        raise ValueError("Invalid workspace request.")
    action, args = request["action"], request["arguments"]
    if not isinstance(args, dict) or action not in FILES | {"run_check"}:
        raise ValueError("Unsupported workspace operation.")
    check = action == "run_check"
    check_name = args.get("check")
    dotnet = check and isinstance(check_name, str) and check_name in DOTNET_CHECKS
    if dotnet:
        target = check_target(args)
    elif check and (set(args) != {"check"} or not isinstance(check_name, str) or check_name not in CHECKS):
        raise ValueError("Unsupported workspace check.")
    root = Path(subprocess.check_output(["docker", "volume", "inspect", "--format",
                "{{.Mountpoint}}", volume], text=True, timeout=10).strip())
    subpath = assigned_subpath(root, request["workspace"])
    # Docker resolves and pins the volume subpath. The worker never mounts the app data volume root.
    mount = f"type=volume,source={volume},target=/work,volume-subpath={subpath},volume-nocopy"
    if check or action in {"read_file", "list_directory"}:
        mount += ",readonly"
    if dotnet:
        return dotnet_check(check_name, target, peer, uid, image, mount, feed_socket)
    name = "symphony-workspace-" + secrets.token_hex(12)
    command = ["docker", "run", "--name", name, "--rm", "-i", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
               "--user", f"{uid}:{uid}", "--pids-limit", "128", "--cpus", "1",
               "--memory", "1g" if check else "128m", "--tmpfs", "/tmp:nosuid,nodev,size=384m",
               "--mount", mount, "--pull", "never"]
    if check:
        command += ["-e", "HOME=/tmp/home", "-e", "DOTNET_CLI_HOME=/tmp/home",
                    "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1", "--entrypoint", "/bin/sh",
                    image, "-ec", CHECK_SCRIPT, "check", *CHECKS[check_name]]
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
