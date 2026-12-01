"""Host operations for the Marketplace updater. Only a verified official release supplies code."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from update_feed import REGISTRY, version

ENGINE = "symphony-mp-engine"
SERVICE = "symphony-marketplace.service"
RECORD = Path("/etc/symphony-marketplace/config.json")
PROGRAMS = Path("/usr/local/lib/symphony-updates")
DATA = "/var/lib/symphony"
CODEX = "/home/symphony/.codex"
OFFLINE = ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges"]


def atomic(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            os.chmod(temp, mode)
            os.replace(temp, path)
            with_dir = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(with_dir)
            finally:
                os.close(with_dir)
        finally:
            temp.unlink(missing_ok=True)


def save_json(path, data, mode=0o600):
    atomic(path, (json.dumps(data, sort_keys=True) + "\n").encode(), mode)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def command(*args, timeout=180, **kwargs):
    # Commands can contain private configuration or service output. Report just the operation.
    result = subprocess.run(args, stdout=kwargs.pop("stdout", subprocess.PIPE), stderr=subprocess.DEVNULL,
                            timeout=timeout, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} failed (exit {result.returncode}).")
    return result.stdout


class MarketplaceHost:
    engine = ENGINE
    data_volume = "symphony-marketplace-data"
    codex_volume = "symphony-marketplace-codex"

    def __init__(self, stage):
        self.stage = stage

    def api(self, path, post=False):
        args = ["docker", "exec", self.engine, "curl", "-fsS", "--max-time", "25"]
        if post:
            args.extend(["-X", "POST"])
        return command(*args, "http://127.0.0.1:8080/api/v1/" + path, timeout=35)

    def control(self, action="status"):
        return json.loads(self.api("management/" + action, post=action != "status"))

    def running_version(self):
        tag = json.loads(self.api("runtime"))["application"]["releaseTag"]
        version(tag)
        return tag

    def current_image(self):
        image = json.loads(RECORD.read_bytes())["symphonyImage"]
        if not image.startswith(REGISTRY + "@sha256:"):
            raise ValueError("This installation uses a custom image. Automatic updates require the official Symphony image.")
        actual = command("docker", "inspect", "--format", "{{.Config.Image}}", self.engine).decode().strip()
        if image != actual:
            raise ValueError("The running image differs from the Marketplace installation record.")
        return image

    def stage_release(self, release):
        image = release["image"]
        command("docker", "pull", image, timeout=1200)
        self.extract_release(image, release)
        old_image = self.current_image()
        old_hash = command(*OFFLINE, "--entrypoint", "sha256sum", old_image,
                           "/opt/symphony/marketplace-host/workspace_broker.py").decode().split()[0]
        atomic(self.stage / "previous-broker-hash", old_hash.encode())
        self.bootstrap(release, validate=True)

    def extract_release(self, image, release):
        labels = json.loads(command("docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image))
        if (labels.get("org.opencontainers.image.version") != release["version"]
                or labels.get("org.opencontainers.image.revision") != release["revision"]):
            raise ValueError("The published image version or source revision differs from its signed manifest.")
        bundle = self.stage / "host"
        shutil.rmtree(bundle, ignore_errors=True)
        bundle.mkdir(mode=0o700, parents=True)
        container = command("docker", "create", "--network", "none", "--read-only", "--cap-drop", "ALL", image).decode().strip()
        try:
            command("docker", "cp", container + ":/opt/symphony/marketplace-host/.", str(bundle))
        finally:
            command("docker", "rm", "-v", container)
        self.verify_files(release)

    def verify_files(self, release):
        bundle = self.stage / "host"
        if {p.name for p in bundle.iterdir()} != set(release["hostFiles"]):
            raise ValueError("The image host bundle does not match the signed file list.")
        for name, checksum in release["hostFiles"].items():
            path = bundle / name
            if path.is_symlink() or not path.is_file() or sha(path) != checksum:
                raise ValueError("A host file failed release checksum verification.")

    def bootstrap(self, release, validate=False):
        record = json.loads(RECORD.read_bytes())
        record["symphonyImage"] = release["image"]
        # The install record replay check uses the exact serialized bytes.
        payload = json.dumps(record, indent=2, ensure_ascii=False).encode() + b"\n"
        if not validate:
            atomic(RECORD, payload)
        env = {**os.environ, "SYMPHONY_CONFIG_B64": base64.b64encode(payload).decode(),
               "SYMPHONY_PREVIOUS_WORKSPACE_BROKER_SHA256": (self.stage / "previous-broker-hash").read_text()}
        args = ["bash", str(self.stage / "host/bootstrap.sh")]
        if validate:
            args.append("--validate-only")
        command(*args, env=env, timeout=1200)

    def stop(self):
        command("systemctl", "stop", SERVICE, timeout=420)

    def start(self):
        command("systemctl", "reset-failed", SERVICE)
        command("systemctl", "start", SERVICE, timeout=900)

    def volume(self, action, old, archive):
        read = action == "backup"
        suffix = ",readonly" if read else ""
        args = [*OFFLINE, "-i", "--mount", f"type=volume,src={self.data_volume},dst={DATA}{suffix}",
                "--mount", f"type=volume,src={self.codex_volume},dst={CODEX}{suffix}",
                "--mount", "type=volume,dst=/tmp",
                "--mount", f"type=bind,src={self.stage / 'volume-helper.py'},dst=/volume-helper.py,readonly",
                "--entrypoint", "python3", old, "-I", "-B", "/volume-helper.py", action]
        with archive.open("wb" if read else "rb") as file:
            command(*args, timeout=1800, **({"stdout": file} if read else {"stdin": file}))
            if read:
                file.flush()
                os.fsync(file.fileno())

    def backup(self, old):
        stage = self.stage
        # These host files are root-owned. Customer worktrees and Codex credentials stay in their volumes.
        paths = [RECORD, Path("/usr/local/sbin/symphony-marketplace-start"), Path("/usr/local/lib/symphony-docs"), PROGRAMS]
        units = Path("/etc/systemd/system")
        paths.extend(p for p in units.glob("symphony-*") if p.suffix in {".socket", ".timer", ".service", ".d"})
        paths.extend(Path("/var/lib/symphony-marketplace") / name for name in ("installed-WORKFLOW.md", "codex-config.toml"))
        command("tar", "-cpf", str(stage / "host-before.tar"), "-C", "/", "--",
                *(str(p.relative_to("/")) for p in paths if p.exists()), timeout=300)
        shutil.copyfile(PROGRAMS / "update_volume.py", stage / "volume-helper.py")
        (stage / "volume-helper.py").chmod(0o444)
        self.volume("backup", old, stage / "volume-before.tar")
        save_json(stage / "backup.json", {name: sha(stage / name) for name in ("host-before.tar", "volume-before.tar")})

    def install(self, release):
        self.verify_files(release)
        self.bootstrap(release)
        self.healthy(release["image"], release["version"])

    def require_ready(self):
        command("systemctl", "is-active", "--quiet", SERVICE)

    def healthy(self, image, tag, require_pause=True):
        self.require_ready()
        self.check_engine(image, tag, require_pause)

    def check_engine(self, image, tag, require_pause=True):
        if self.api("health").strip() != b"Healthy" or self.running_version() != tag or self.current_image() != image:
            raise RuntimeError("The running host did not confirm the expected healthy release.")
        state = self.control()
        if require_pause and (not state["paused"] or not state["quiescent"]):
            raise RuntimeError("The host started dispatch before update verification completed.")

    def rollback(self, old, tag):
        digests = json.loads((self.stage / "backup.json").read_bytes())
        for name in ("host-before.tar", "volume-before.tar"):
            if sha(self.stage / name) != digests[name]:
                raise RuntimeError("The recovery snapshot failed verification.")
        self.stop()
        command("tar", "-xpf", str(self.stage / "host-before.tar"), "-C", "/")
        self.volume("restore", old, self.stage / "volume-before.tar")
        command("systemctl", "daemon-reload")
        self.start()
        self.healthy(old, tag)
