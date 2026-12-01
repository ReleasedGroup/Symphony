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
NPM_SOCKET = "/run/symphony-npm/feed.sock"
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


def project_check(check, options, peer, uid, image, mount, feed_socket, npm_socket):
    # Docker seeds the empty volume with private, worker-owned source and home directories.
    scratch = "symphony-check-" + secrets.token_hex(12)
    deadline = time.monotonic() + DOTNET_CHECK_SECONDS
    subprocess.run(["docker", "volume", "create", scratch], check=True, stdout=subprocess.DEVNULL, timeout=12)
    try:
        browser = check == "playwright_test"
        for phase in ("restore", "test" if browser else DOTNET_CHECKS[check]):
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
            if browser:
                command += ["--shm-size", "256m", "-e", "CI=true", "-e", "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1",
                            "-e", "PATH=/opt/symphony-playwright/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"]
            if phase == "restore":
                command += ["--mount", mount, "--sysctl", "net.ipv4.ip_unprivileged_port_start=443"]
                if not browser or "dotnetTarget" in options:
                    command += ["--mount", f"type=bind,source={feed_socket},target=/run/symphony-nuget.sock,readonly",
                                "--add-host", "api.nuget.org:127.0.0.1", "-e", "NUGET_ENHANCED_MAX_NETWORK_TRY_COUNT=3",
                                "-e", "NUGET_ENHANCED_NETWORK_RETRY_DELAY_MILLISECONDS=1000"]
                if browser and "npmProject" in options:
                    command += ["--mount", f"type=bind,source={npm_socket},target=/run/symphony-npm.sock,readonly",
                                "--add-host", "registry.npmjs.org:127.0.0.2"]
                for key in ("NO_PROXY", "no_proxy"):
                    command += ["-e", key + "=api.nuget.org,registry.npmjs.org,localhost,127.0.0.1"]
            command += ["--entrypoint", "/usr/bin/node", image]
            if browser:
                command += ["/opt/symphony/playwright-check.cjs", phase, json.dumps(options)]
            else:
                command += ["/opt/symphony/dotnet-check.cjs", phase]
                if "target" in options:
                    command.append(options["target"])
            try:
                code, output, truncated = run_container(command, name, b"", peer, deadline - time.monotonic(), 32768)
            except TimeoutError:
                return {"exitCode": 124, "phase": phase, "output": f"The {phase} phase reached the {DOTNET_CHECK_SECONDS}s check deadline.", "truncated": False}
            if code or phase != "restore":
                return {"exitCode": code, "phase": phase, "output": output.decode("utf-8", errors="replace"), "truncated": truncated}
    finally:
        subprocess.run(["docker", "volume", "rm", scratch], stdout=subprocess.DEVNULL, check=True, timeout=12)


def project_options(args, browser):
    allowed = {"target", "dotnetTarget", "npmProject"} if browser else {"target"}
    if set(args) - allowed - {"check"}:
        raise ValueError("Unsupported workspace check arguments.")
    options = {}
    for key in allowed.intersection(args):
        value = args[key]
        if key == "npmProject" and value == ".":
            options[key] = value
            continue
        if not isinstance(value, str):
            raise ValueError("Choose a worktree-relative path for " + key + ".")
        value = value.removeprefix("./")
        if not re.fullmatch(r"[^\x00-\x1f\\]{1,1024}", value) or any(part in {"", ".", ".."} for part in value.split("/")):
            raise ValueError("Choose a worktree-relative path for " + key + ".")
        if key == "dotnetTarget" or not browser:
            if Path(value).suffix.lower() not in {".sln", ".slnx", ".csproj", ".fsproj", ".vbproj"}:
                raise ValueError("Choose a relative .NET project or solution in the assigned worktree.")
        elif key == "target" and not re.fullmatch(r"(?:playwright\.config\.[cm]?[jt]s|.+\.test\.[cm]?js)", Path(value).name):
            raise ValueError("Choose a Playwright configuration or a Node .test.js, .test.cjs or .test.mjs file.")
        options[key] = value
    return options


def execute(request, peer, uid, image, volume=DATA_VOLUME, feed_socket=NUGET_SOCKET, npm_socket=NPM_SOCKET):
    if not isinstance(request, dict) or set(request) != {"workspace", "action", "arguments"}:
        raise ValueError("Invalid workspace request.")
    action, args = request["action"], request["arguments"]
    if not isinstance(args, dict) or action not in FILES | {"run_check"}:
        raise ValueError("Unsupported workspace operation.")
    check = action == "run_check"
    check_name = args.get("check")
    project = check and isinstance(check_name, str) and (check_name in DOTNET_CHECKS or check_name == "playwright_test")
    if project:
        options = project_options(args, check_name == "playwright_test")
    elif check and (set(args) != {"check"} or not isinstance(check_name, str) or check_name not in CHECKS):
        raise ValueError("Unsupported workspace check.")
    root = Path(subprocess.check_output(["docker", "volume", "inspect", "--format",
                "{{.Mountpoint}}", volume], text=True, timeout=10).strip())
    subpath = assigned_subpath(root, request["workspace"])
    # Docker resolves and pins the volume subpath. The worker never mounts the app data volume root.
    mount = f"type=volume,source={volume},target=/work,volume-subpath={subpath},volume-nocopy"
    if check or action in {"read_file", "list_directory"}:
        mount += ",readonly"
    if project:
        return project_check(check_name, options, peer, uid, image, mount, feed_socket, npm_socket)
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
