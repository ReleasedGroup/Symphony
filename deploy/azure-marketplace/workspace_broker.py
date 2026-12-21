"""Run one fixed operation in a disposable container scoped to an assigned worktree."""
import hashlib
import json
import os
import pwd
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from workspace_policy import WEB_TOOLS, command_args, development_environments, open_directory, parts, read_path, read_regular, revision, select_image

DATA_VOLUME = "symphony-marketplace-data"
SOCKET = "/run/symphony-workspace/broker.sock"
NUGET_SOCKET = "/run/symphony-nuget/feed.sock"
NPM_SOCKET = "/run/symphony-npm/feed.sock"
DOTNET_CHECK_SECONDS = 900
PROFILE_CHECKS = {"npm_script", "npm_lock", "php_lint", "php_test", "composer_validate", "python_tests"}
DOTNET_CHECKS = {"dotnet_build": "build", "dotnet_test": "test"}
MAX_FRAME = 2 * 1024 * 1024
FILES = {"list_directory", "read_file", "write_file", "delete_file", "make_directory"}
CHECKS = {
    "npm_test": ["npm", "--offline", "--ignore-scripts", "test"],
    "node_test": ["node", "--test"],
    "python_unittest": ["python3", "-B", "-m", "unittest", "discover", "-v"],
}
GIT_DIFF_CHECK_SCRIPT = """set -eu
git init --bare --quiet /tmp/check.git
export GIT_COMMON_DIR=/tmp/check.git GIT_OBJECT_DIRECTORY=/git-objects
exec git --git-dir=/assigned-git --work-tree=/work -c core.fsmonitor=false diff --check --no-ext-diff --no-textconv --
"""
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
    # The publisher requests blobs by issue number. Never guess between two checkouts.
    if re.fullmatch(r"[1-9][0-9]{0,9}", key):
        suffix = hashlib.sha256(("#" + key).encode()).hexdigest()[:24]
        current = relative.with_name(f"_{key}-{suffix}")
        if os.path.lexists(root / current):
            if os.path.lexists(root / relative):
                raise ValueError("Ambiguous legacy issue worktree. Archive it before publishing.")
            relative = current
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("An existing, physical issue worktree is required.")
    return relative.as_posix()


def git_diff_mounts(root, volume, subpath):
    # Git writes these pointers in the engine's filesystem namespace. Check both sides
    # before exposing only this checkout's registration and its Git objects read-only.
    data = Path("/var/lib/symphony")
    work = Path(subpath)

    def pointer(directory, name, prefix=""):
        fd = open_directory(root, directory.parts)
        try:
            content, _ = read_regular(fd, name)
        finally:
            os.close(fd)
        value = content.decode("utf-8").rstrip("\r\n")
        if not value.startswith(prefix) or not value[len(prefix):] or len(value) > 4096 or any(ord(c) < 32 or c == "," for c in value):
            raise ValueError("Invalid assigned Git worktree registration.")
        target = Path(os.path.normpath(data / directory / value[len(prefix):]))
        return target.relative_to(data)

    registration = pointer(work, ".git", "gitdir: ")
    common = registration.parent.parent
    if (registration.parent.name != "worktrees" or common.name != ".git" or len(common.parts) < 3
            or common.parts[0] != "workspaces" or common.parts[1] in {"worktrees", "issue-attachments"}
            or pointer(registration, "gitdir") != work / ".git" or pointer(registration, "commondir") != common):
        raise ValueError("Git metadata does not belong to the assigned worktree.")
    index = root / registration / "index"
    if index.resolve(strict=True) != index or not index.is_file():
        raise ValueError("The assigned worktree must have a regular Git index.")
    mounts = []
    for directory, target in ((registration, "/assigned-git"), (common / "objects", "/git-objects")):
        path = root / directory
        if path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError("The assigned Git metadata must be a physical directory.")
        mounts += ["--mount", f"type=volume,source={volume},target={target},volume-subpath={directory.as_posix()},volume-nocopy,readonly"]
    return mounts


def attachment_mount(root, volume, workspace, repository):
    match = re.fullmatch(r"_([1-9][0-9]{0,9})-([0-9a-f]{24})", workspace)
    if match and hashlib.sha256(("#" + match[1]).encode()).hexdigest()[:24] == match[2]:
        workspace = match[1]
    if not repository or not re.fullmatch(r"[1-9][0-9]*", workspace):
        return []
    namespace = hashlib.sha256(("https://github.com/" + repository.lower()).encode()).hexdigest()
    subpath = Path("workspaces", "issue-attachments", namespace, workspace)
    path = root / subpath
    if not path.exists():
        return []
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("Invalid issue attachment directory.")
    target = "/var/lib/symphony/" + subpath.as_posix()
    return ["--mount", f"type=volume,source={volume},target={target},volume-subpath={subpath.as_posix()},volume-nocopy,readonly",
            "-e", "SYMPHONY_ATTACHMENTS_DIR=" + target]


class CheckSummary:
    """Keep result lines even when test coverage or webpack output exceeds the log window."""
    match = re.compile(r"^(Test Files\b|Tests\s+\d|Ran \d+ tests?\b|OK$|FAILED\b|Linted \d+ PHP files|webpack\b|Copied \d+|.{0,100}checks passed\b)", re.I)

    def __init__(self):
        self.partial = b""
        self.lines = []

    def feed(self, data):
        lines = (self.partial + data).split(b"\n")
        self.partial = lines.pop()[-2048:]
        for raw in lines:
            line = re.sub(r"\x1b\[[0-9;]*m", "", raw[:2048].decode(errors="replace")).strip()
            if self.match.search(line):
                self.lines.append(line[:256])
                del self.lines[:-8]


def run_container(command, name, data, peer, seconds, limit, summary=None):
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
                    if summary is not None:
                        summary.feed(chunk or b"\n")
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
        if name:
            subprocess.run(["docker", "rm", "-fv", name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=12, check=False)


def release_web_image(engine):
    ref = subprocess.check_output(["docker", "image", "inspect", "--format",
                '{{index .Config.Labels "io.symphony.web-tools.image"}}', engine], text=True, timeout=12).strip()
    if not re.fullmatch(r"[a-z0-9./_-]+@sha256:[0-9a-f]{64}", ref):
        raise ValueError("This Symphony release does not include the Web tools image reference.")
    return ref


def resolve_runner(ref, peer, deadline):
    # A tag can move between pull and run. Both phases use the resolved local image ID.
    inspect = ["docker", "image", "inspect", "--format", "{{.Id}}", ref]
    pinned = "@sha256:" in ref or ref.startswith("sha256:")
    if pinned:
        cached = subprocess.run(inspect, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=12)
        if cached.returncode == 0 and re.fullmatch(r"sha256:[0-9a-f]{64}", cached.stdout.strip()):
            return cached.stdout.strip()
    code, _, _ = run_container(["docker", "pull", "--platform", "linux/amd64", ref], None, b"", peer,
                               min(180, deadline - time.monotonic()), 32768)
    if code:
        raise ValueError("Could not pull the selected image. Check the image reference and registry access on the VM.")
    resolved = subprocess.check_output(inspect, text=True, timeout=12).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", resolved):
        raise ValueError("Docker did not return a valid image ID.")
    return resolved


def project_check(check, options, peer, uid, engine, mount, feed_socket, npm_socket, *, selected_image=None, recipe=None, inputs=()):
    # Docker seeds the empty volume with private, worker-owned source and home directories.
    scratch = "symphony-check-" + secrets.token_hex(12)
    deadline = time.monotonic() + DOTNET_CHECK_SECONDS
    profile = check in PROFILE_CHECKS
    image = resolve_runner(selected_image, peer, deadline) if selected_image else engine
    subprocess.run(["docker", "volume", "create", scratch], check=True, stdout=subprocess.DEVNULL, timeout=12)
    try:
        browser = check == "playwright_test"
        final_phase = "save" if check == "npm_lock" else DOTNET_CHECKS.get(check, "test")
        for phase in ("restore", final_phase):
            name = scratch + "-" + phase
            workdir = Path("/opt/symphony-check/source")
            if recipe and phase == "test":
                workdir /= recipe["directory"]
            command = ["docker", "run", "--name", name, "--rm", "-i", "--network", "none", "--read-only",
                       "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
                       "--user", f"{uid}:{uid}", "--pids-limit", "256", "--cpus", "2", "--memory", "3g",
                       "--tmpfs", "/tmp:nosuid,nodev,size=128m", "--pull", "never",
                       "--mount", f"type=volume,source={scratch},target=/opt/symphony-check" + (",readonly" if phase == "save" else ""),
                       "--workdir", str(workdir), "-e", "HOME=/opt/symphony-check/home",
                       "-e", "DOTNET_CLI_HOME=/opt/symphony-check/home", "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1",
                       "-e", "DOTNET_NOLOGO=1", "-e", "NUGET_PACKAGES=/opt/symphony-check/home/.nuget/packages",
                       "-e", "TMPDIR=/opt/symphony-check/home/tmp"]
            if profile or recipe:
                command += ["-e", "CI=true", "-e", "COMPOSER_DISABLE_NETWORK=1"]
            if browser:
                command += ["--shm-size", "256m", "-e", "CI=true", "-e", "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1",
                            "-e", "PATH=/opt/symphony-playwright/node_modules/.bin:/usr/local/bin:/usr/bin:/bin"]
            command.extend(inputs)
            if phase == "restore":
                command += ["--mount", mount, "--sysctl", "net.ipv4.ip_unprivileged_port_start=443"]
                if check in DOTNET_CHECKS or "dotnetTarget" in options:
                    command += ["--mount", f"type=bind,source={feed_socket},target=/run/symphony-nuget.sock,readonly",
                                "--add-host", "api.nuget.org:127.0.0.1", "-e", "NUGET_ENHANCED_MAX_NETWORK_TRY_COUNT=3",
                                "-e", "NUGET_ENHANCED_NETWORK_RETRY_DELAY_MILLISECONDS=1000"]
                if (browser and "npmProject" in options) or check in {"npm_script", "npm_lock"}:
                    command += ["--mount", f"type=bind,source={npm_socket},target=/run/symphony-npm.sock,readonly",
                                "--add-host", "registry.npmjs.org:127.0.0.2"]
                for key in ("NO_PROXY", "no_proxy"):
                    command += ["-e", key + "=api.nuget.org,registry.npmjs.org,localhost,127.0.0.1"]
            if phase == "save":
                # Only the trusted importer sees the writable checkout. It copies one regular file at the expected revision.
                directory = options.get("workingDirectory", ".")
                path = (Path(directory) / "package-lock.json").as_posix()
                request = {"action": "import_npm_lock", "arguments": {"path": path, "expectedRevision": options["expectedRevision"]}}
                command += ["--mount", mount.removesuffix(",readonly"), "--entrypoint", "/usr/bin/python3", engine,
                            "-I", "-B", "/opt/symphony/workspace-files.py"]
                code, output, truncated = run_container(command, name, json.dumps(request).encode(), peer,
                                                       deadline - time.monotonic(), 32768)
                if code or truncated:
                    raise ValueError("The isolated lockfile importer failed.")
                result = json.loads(output)
                if "error" in result:
                    raise ValueError(result["error"])
                return {"exitCode": 0, "phase": "save", "path": path, "revision": result["result"]["revision"],
                        "output": "Saved the generated npm lockfile to the assigned worktree.", "summary": f"Updated {path}.", "truncated": False}
            if recipe and phase == "restore":
                command += ["--entrypoint", "/usr/bin/node", engine, "/opt/symphony/prepare-check.cjs", recipe["directory"]]
            elif recipe:
                program, *args = command_args(recipe["command"])
                command += ["--entrypoint", program, image, *args]
            elif profile:
                command += ["--entrypoint", "/usr/bin/node", image, "/opt/symphony/web-check.cjs", phase, check, json.dumps(options)]
            elif browser:
                command += ["--entrypoint", "/usr/bin/node", image, "/opt/symphony/playwright-check.cjs", phase, json.dumps(options)]
            else:
                command += ["--entrypoint", "/usr/bin/node", image, "/opt/symphony/dotnet-check.cjs", phase]
                if "target" in options:
                    command.append(options["target"])
            summary = CheckSummary() if selected_image else None
            try:
                code, output, truncated = run_container(command, name, b"", peer, deadline - time.monotonic(), 32768,
                                                        summary=summary)
            except TimeoutError:
                return {"exitCode": 124, "phase": phase, "output": f"The {phase} phase reached the {DOTNET_CHECK_SECONDS}s check deadline.", "truncated": False}
            if code or phase != "restore":
                result = {"exitCode": code, "phase": phase, "output": output.decode("utf-8", errors="replace"), "truncated": truncated}
                if summary is not None:
                    result["summary"] = "\n".join(summary.lines) or f"{check} {phase} exited with code {code}."
                return result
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


def profile_options(check, args):
    fields = {"npm_script": {"script"}, "npm_lock": {"expectedRevision"}, "php_lint": {"target"},
              "php_test": {"target", "inputFiles"}, "python_tests": {"target", "pattern"}, "composer_validate": set()}
    options = {k: v for k, v in args.items() if k != "check"}
    if options.keys() - fields[check] - {"workingDirectory"}:
        raise ValueError("Unsupported project check options.")
    inputs = options.get("inputFiles", [])
    if not isinstance(inputs, list) or len(inputs) > 16:
        raise ValueError("Select up to 16 input files for the PHP test.")
    selectors = [options[key] for key in ("workingDirectory", "target") if key in options]
    for value in selectors + inputs:
        if not isinstance(value, str) or len(value) > 1024 or re.search(r"[\x00-\x1f\\]", value):
            raise ValueError("Choose a relative worktree path.")
        parts(value, allow_root=True)
    if check == "php_test" and not options.get("target", "").endswith(".php"):
        raise ValueError("Select a PHP test file.")
    if check == "npm_script" and (not isinstance(options.get("script"), str) or
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9:_-]{0,100}", options["script"])):
        raise ValueError("Select a named package.json script.")
    if check == "npm_lock" and ("expectedRevision" not in options or
            (options["expectedRevision"] is not None and (not isinstance(options["expectedRevision"], str)
             or not re.fullmatch(r"[0-9a-f]{64}", options["expectedRevision"])))):
        raise ValueError("Supply the previous lockfile revision, or null when creating one.")
    if "pattern" in options and (not isinstance(options["pattern"], str) or
            not re.fullmatch(r"[A-Za-z0-9_*?.-]{1,128}", options["pattern"])):
        raise ValueError("Select a Python test filename pattern.")
    return options


def volume_root(volume):
    return Path(subprocess.check_output(["docker", "volume", "inspect", "--format",
                "{{.Mountpoint}}", volume], text=True, timeout=10).strip())


def publication_blob(request, volume=DATA_VOLUME):
    if (set(request) != {"action", "workspace", "path", "worktreeSha256"} or request["action"] != "publication_blob"
            or not isinstance(request["workspace"], str) or not re.fullmatch(r"[1-9][0-9]{0,9}", request["workspace"])
            or not isinstance(request["worktreeSha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", request["worktreeSha256"])):
        raise ValueError("Invalid worktree publication reference.")
    root = volume_root(volume)
    issue = parts(assigned_subpath(root, request["workspace"]))
    content = read_path(root, issue + parts(request["path"]))
    if revision(content) != request["worktreeSha256"]:
        raise ValueError("The worktree file revision changed. Read it again before publishing.")
    return content


def execute(request, peer, uid, image, volume=DATA_VOLUME, feed_socket=NUGET_SOCKET, npm_socket=NPM_SOCKET, *, catalog=None, repository=None):
    if not isinstance(request, dict) or set(request) != {"workspace", "action", "arguments"}:
        raise ValueError("Invalid workspace request.")
    action, args = request["action"], request["arguments"]
    if not isinstance(args, dict) or action not in FILES | {"run_check"}:
        raise ValueError("Unsupported workspace operation.")
    check = action == "run_check"
    check_name = args.get("check")
    profile = check and isinstance(check_name, str) and check_name in PROFILE_CHECKS
    named = check and check_name == "environment_check"
    project = check and isinstance(check_name, str) and (profile or named or check_name in DOTNET_CHECKS or check_name == "playwright_test")
    selected, recipe = None, None
    if profile or named:
        entry = select_image(development_environments(catalog or {}), args.get("environment"))
        selected = entry["image"]
        if named:
            if args.keys() - {"check", "environment", "task"}:
                raise ValueError("Select an environment and a named check from the tool catalog.")
            recipe = next((item for item in entry["checks"] if item["name"] == args.get("task")), None)
            if recipe is None:
                raise ValueError("Choose a named check registered for this image.")
            options = {}
        else:
            if selected != WEB_TOOLS:
                raise ValueError("Select a Web tools environment for this check, or use environment_check for a custom image.")
            options = profile_options(check_name, {k: v for k, v in args.items() if k != "environment"})
    elif project:
        options = project_options(args, check_name == "playwright_test")
    elif check and (set(args) != {"check"} or not isinstance(check_name, str) or check_name not in {*CHECKS, "git_diff_check"}):
        raise ValueError("Unsupported workspace check.")
    root = volume_root(volume)
    subpath = assigned_subpath(root, request["workspace"])
    # Docker resolves and pins the volume subpath. The worker never mounts the app data volume root.
    mount = f"type=volume,source={volume},target=/work,volume-subpath={subpath},volume-nocopy"
    if check or action in {"read_file", "list_directory"}:
        mount += ",readonly"
    inputs = attachment_mount(root, volume, request["workspace"], repository) if check and check_name != "git_diff_check" else []
    if project:
        if selected == WEB_TOOLS:
            selected = release_web_image(image)
        return project_check(check_name, options, peer, uid, image, mount, feed_socket, npm_socket,
                             selected_image=selected, recipe=recipe, inputs=inputs)
    name = "symphony-workspace-" + secrets.token_hex(12)
    command = ["docker", "run", "--name", name, "--rm", "-i", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
               "--user", f"{uid}:{uid}", "--pids-limit", "128", "--cpus", "1",
               "--memory", "1g" if check else "128m", "--tmpfs", "/tmp:nosuid,nodev,size=384m",
               "--mount", mount, "--pull", "never"]
    if check:
        if check_name == "git_diff_check":
            command += git_diff_mounts(root, volume, subpath)
            command += ["-e", "HOME=/tmp", "-e", "GIT_CONFIG_NOSYSTEM=1", "-e", "GIT_CONFIG_GLOBAL=/dev/null",
                        "-e", "GIT_OPTIONAL_LOCKS=0", "-e", "GIT_ALLOW_PROTOCOL=", "--workdir", "/work", "--entrypoint", "/bin/sh",
                        image, "-ec", GIT_DIFF_CHECK_SCRIPT]
        else:
            command.extend(inputs)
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
        publisher = uid == pwd.getpwnam("symphony-publish").pw_uid
        if not uid or (not publisher and uid != os.stat(SOCKET).st_uid):
            raise PermissionError("Unauthorized workspace client.")
        peer.settimeout(10)
        with peer.makefile("rb") as stream:
            frame = stream.readline(MAX_FRAME + 1)
        if not frame.endswith(b"\n") or len(frame) > MAX_FRAME:
            raise ValueError("Invalid workspace request frame.")
        request = json.loads(frame)
        if publisher:
            content = publication_blob(request)
            peer.sendall(json.dumps({"size": len(content)}).encode() + b"\n" + content)
            return
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        config = json.loads((credentials / "config").read_text())
        image = config["symphonyImage"]
        catalog = None
        if request.get("action") == "run_check" and request.get("arguments", {}).get("check") in PROFILE_CHECKS | {"environment_check"}:
            catalog = json.loads((credentials / "catalog").read_text())
        print(json.dumps({"result": execute(request, peer, uid, image, catalog=catalog,
                                             repository=config["githubOwner"] + "/" + config["githubRepo"])}), flush=True)


if __name__ == "__main__":
    def stop(_signal, _frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except (TypeError, ValueError, OSError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, TimeoutError)) else "Isolated workspace worker unavailable."
        print(json.dumps({"error": message}), flush=True)
