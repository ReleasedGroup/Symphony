"""Exercise the bundled and custom development images through the production broker on a disposable issue volume."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/azure-marketplace"))
import workspace_broker as broker


@contextmanager
def private_check_image(web_image):
    """Test the same root-owned Docker credential configuration the VM broker uses."""
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as cleanup:
        directory = Path(temporary)
        credentials = directory / "registry"
        credentials.mkdir(mode=0o700)
        anonymous = directory / "anonymous"
        anonymous.mkdir()
        password = secrets.token_urlsafe(32)
        hashed = subprocess.check_output(["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "php",
            web_image, "-r", "echo password_hash(trim(stream_get_contents(STDIN)), PASSWORD_BCRYPT);"], input=password.encode())
        users = directory / "users"
        users.write_bytes(b"runner:" + hashed + b"\n")
        registry = subprocess.check_output(["docker", "create", "-p", "127.0.0.1::5000",
            "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=fixture",
            "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/tmp/users", "registry:2"], text=True).strip()
        cleanup.callback(subprocess.run, ["docker", "rm", "-fv", registry], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "cp", str(users), registry + ":/tmp/users"], check=True)
        subprocess.run(["docker", "start", registry], check=True, stdout=subprocess.DEVNULL)
        address = subprocess.check_output(["docker", "port", registry, "5000/tcp"], text=True).strip()
        client = ["docker", "--config", str(credentials)]
        for _ in range(20):
            login = subprocess.run([*client, "login", "--username", "runner", "--password-stdin", address],
                                   input=password.encode(), capture_output=True, timeout=10)
            if login.returncode == 0:
                break
            time.sleep(.25)
        else:
            raise RuntimeError("The loopback registry did not accept its test credential.")
        source = "python:3.13-alpine"
        subprocess.run(["docker", "pull", "--platform", "linux/amd64", source], check=True, stdout=subprocess.DEVNULL)
        ref = address + "/toolchains/python:verify"
        subprocess.run(["docker", "tag", source, ref], check=True)
        cleanup.callback(subprocess.run, ["docker", "image", "rm", ref], check=False, stdout=subprocess.DEVNULL)
        subprocess.run([*client, "push", ref], check=True, stdout=subprocess.DEVNULL)
        denied = subprocess.run(["docker", "--config", str(anonymous), "pull", ref], capture_output=True)
        if denied.returncode == 0:
            raise AssertionError("The test registry unexpectedly allowed an anonymous pull.")
        with patch.dict(os.environ, {"DOCKER_CONFIG": str(credentials)}):
            yield ref



def main(web_image, engine=None):
    engine = engine or web_image
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        volume = subprocess.check_output(["docker", "volume", "create"], text=True).strip()
        stack.callback(subprocess.run, ["docker", "volume", "rm", volume], check=True)
        uid = int(subprocess.check_output(["docker", "run", "--rm", "--network", "none", "--entrypoint", "id", engine, "-u"]))
        root = broker.volume_root(volume)
        work = root / "workspaces/worktrees/42"
        web = work / "app/web"
        web.mkdir(parents=True)
        (work / "tests").mkdir()
        package = {"name": "symphony-profile-proof", "version": "1.0.0",
                   "scripts": {"test:unit": "node -e \"require('node:assert').equal(process.versions.node.split('.')[0], '24')\""}}
        (web / "package.json").write_text(json.dumps(package))
        (work / "tests/smoke.php").write_text(
            "<?php if (($argv[1] ?? '') === '' || json_decode(file_get_contents($argv[1]))->name !== 'symphony/profile-proof') exit(2); "
            "exit(extension_loaded('pdo_sqlite') && extension_loaded('pcntl') ? 0 : 1);")
        (work / "tests/test_runtime.py").write_text(
            "import subprocess, unittest, yaml\nclass Runtime(unittest.TestCase):\n"
            " def test_php(self):\n  self.assertEqual(yaml.safe_load('ready: true'), {'ready': True})\n"
            "  subprocess.run(['php', 'tests/smoke.php', 'composer.json'], check=True)\n")
        (work / "composer.json").write_text(json.dumps({"name": "symphony/profile-proof", "description": "Profile fixture",
                                                        "license": "MIT", "require": {"php": "8.5.*"}}))
        for path in [work, *work.rglob("*")]:
            os.chown(path, uid, uid)
        endpoint = Path(directory) / "npm.sock"
        relay = subprocess.Popen(["systemd-socket-activate", "--listen=" + str(endpoint),
                                  "/lib/systemd/systemd-socket-proxyd", "registry.npmjs.org:443"])
        stack.callback(relay.wait, timeout=10)
        stack.callback(relay.terminate)
        for _ in range(100):
            if endpoint.is_socket():
                break
            if relay.poll() is not None:
                raise RuntimeError("The npm relay failed to start.")
            time.sleep(.05)
        endpoint.chmod(0o666)
        client, peer = socket.socketpair()
        stack.enter_context(client)
        stack.enter_context(peer)

        web_id = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", web_image], text=True).strip()
        # The release manifest digest exists after pushing. Use the exact locally built image in pre-publication checks.
        stack.enter_context(patch.object(broker, "release_web_image", return_value=web_id))
        python_image = stack.enter_context(private_check_image(web_image))
        catalog = {"developmentEnvironments": {"default": "web", "images": [
            {"id": "web", "name": "Web tools", "image": "builtin:web-tools", "checks": []},
            {"id": "python", "name": "Python", "image": python_image, "checks": [
                {"name": "Unit tests", "directory": "tests", "command": "python verify.py"}]}]}}
        (work / "tests/verify.py").write_text(
            "import os, pathlib, sys\n"
            "assert sys.version_info[:2] == (3, 13) and os.getuid() != 0\n"
            "assert pathlib.Path.cwd().name == 'tests' and not pathlib.Path('/work').exists()\n"
            "assert not pathlib.Path('/run/symphony-workspace/broker.sock').exists()\n"
            "assert not any(os.getenv(k) for k in ('GITHUB_TOKEN', 'OPENAI_API_KEY', 'DOCKER_CONFIG'))\n"
            "assert not pathlib.Path('/etc/symphony-marketplace/registry').exists()\n"
            "pathlib.Path('check-output').write_text('disposable')\n")
        (work / "tests/verify.py").chmod(0o644)

        def check(name, **options):
            result = broker.execute({"workspace": "42", "action": "run_check", "arguments": {"check": name, **options}},
                                    peer, uid, engine, volume, npm_socket=str(endpoint), catalog=catalog)
            if result["exitCode"]:
                raise AssertionError(result["output"])
            print(name, result["phase"], flush=True)
            return result

        check("environment_check", environment="python", task="Unit tests")
        assert not (work / "tests/check-output").exists()
        check("php_lint", target="tests")
        check("php_test", target="tests/smoke.php", inputFiles=["composer.json"])
        check("python_tests", target="tests", pattern="test_*.py")
        check("composer_validate")
        generated = check("npm_lock", workingDirectory="app/web", expectedRevision=None)
        path = web / "package-lock.json"
        assert generated["path"] == "app/web/package-lock.json"
        assert generated["revision"] == hashlib.sha256(path.read_bytes()).hexdigest()
        check("npm_script", workingDirectory="app/web", script="test:unit")
        assert not (web / "node_modules").exists()
        try:
            check("npm_lock", workingDirectory="app/web", expectedRevision=None)
        except ValueError as exc:
            assert "revision changed" in str(exc)
        else:
            raise AssertionError("A stale generated file replaced the worktree lock.")


if __name__ == "__main__":
    main(*sys.argv[1:])
