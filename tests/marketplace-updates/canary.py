"""Rehearse a Marketplace engine upgrade and rollback on disposable Docker volumes."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

MARKETPLACE = Path(__file__).resolve().parents[2] / "deploy/azure-marketplace"
sys.path.insert(0, str(MARKETPLACE))
from marketplace_update import Updater
from package import HOST_COMPONENTS
from update_feed import REGISTRY, REPO, STABLE, validate_manifest, version
from update_host import CODEX, DATA, OFFLINE, MarketplaceHost, command, save_json, sha


def previous_image(target):
    tags = command("gh", "api", "--paginate", f"repos/{REPO}/releases?per_page=100", "--jq",
                   '.[] | select(.draft == false and .prerelease == false and '
                   '(.assets | any(.name == "symphony-container-image.txt"))) | .tag_name').decode().splitlines()
    previous = max((tag for tag in tags if STABLE.fullmatch(tag) and version(tag) < version(target)), key=version)
    image = command("gh", "release", "download", previous, "--repo", REPO, "-p",
                    "symphony-container-image.txt", "-O", "-").decode().strip()
    if not re.fullmatch(re.escape(REGISTRY) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("Previous stable release is missing its official image digest.")
    return previous, image


WORKFLOW = """---
tracker:
  kind: github
  endpoint: http://127.0.0.1:1/graphql
  api_key: disposable
  owner: fixture
  repo: upgrade
workspace:
  root: /var/lib/symphony/workspaces
---
Preserved customer instructions.
"""
SEED = """
import sqlite3
db = sqlite3.connect('/var/lib/symphony/data/symphony.db')
with db:
    db.execute("INSERT INTO retry_queue (IssueId, IssueIdentifier, RunId, OwnerInstanceId, Attempt, DueAtUtc, "
               "DelayType, MaxBackoffMs, CreatedAtUtc, UpdatedAtUtc) VALUES (?,?,?,?,?,?,?,?,?,?)",
               ('canary', 'fixture/upgrade#1', 'canary-run', 'canary-host', 1, '2099-01-01 00:00:00+00:00',
                'failure', 30000, '2026-01-01 00:00:00+00:00', '2026-01-01 00:00:00+00:00'))
"""
CORRUPT = """
from pathlib import Path
import sqlite3
with sqlite3.connect('/var/lib/symphony/data/symphony.db') as db:
    db.execute("DELETE FROM retry_queue WHERE IssueId='canary'")
Path('/home/symphony/.codex/config.toml').write_text('# failed migration')
"""


class CanaryHost(MarketplaceHost):
    """Replace systemd and Azure identity with local container lifecycle. Exercise production volume and API code."""
    def __init__(self, root, image, fail):
        super().__init__(root / "private/stage")
        # The rootless test daemon and the unprivileged engine need traversal to their exact bind mounts.
        root.chmod(0o711)
        root.joinpath("public").mkdir(mode=0o755)
        self.public = root / "public"
        self.public.chmod(0o755)
        self.stage.mkdir(parents=True)
        for directory in (self.stage.parent, self.stage):
            directory.chmod(0o711)
        self.engine = "symphony-update-" + uuid4().hex
        self.data_volume = self.engine + "-data"
        self.codex_volume = self.engine + "-codex"
        self.image = image
        self.fail = fail
        self.mounts = ["--mount", f"type=volume,src={self.data_volume},dst={DATA}",
                       "--mount", f"type=volume,src={self.codex_volume},dst={CODEX}"]

    def prepare(self):
        for name in (self.data_volume, self.codex_volume):
            command("docker", "volume", "create", name)
        command(*OFFLINE, "--user", "0", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", *self.mounts,
                "--entrypoint", "/opt/symphony/marketplace-storage.sh", self.image, "--own-volumes")
        command(*OFFLINE, "-i", *self.mounts, "--entrypoint", "sh", self.image, "-ec",
                'cat > /var/lib/symphony/config/WORKFLOW.md; echo "{}" > /var/lib/symphony/config/appsettings.json; '
                'echo "# saved settings" > /home/symphony/.codex/config.toml; '
                'echo saved > /var/lib/symphony/workspaces/issue-work.txt', input=WORKFLOW.encode())
        self.start()
        command("docker", "exec", self.engine, "python3", "-c", SEED)

    def start(self):
        command("docker", "run", "-d", "--name", self.engine, "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", *self.mounts, "-e", "ManagedLease__Enabled=false",
                "--mount", f"type=bind,src={self.public},dst=/run/symphony-updates/public,readonly",
                "-e", "MarketplaceUpdates__Directory=/run/symphony-updates",
                self.image, DATA + "/config/WORKFLOW.md", "--port", "8080")
        for _ in range(100):
            try:
                if self.api("health").strip() == b"Healthy":
                    return
            except RuntimeError:
                pass
            time.sleep(.15)
        raise RuntimeError("Disposable Symphony engine did not become healthy.")

    def stop(self):
        command("docker", "stop", "-t", "60", self.engine)
        command("docker", "rm", "-v", self.engine)

    def current_image(self):
        return command("docker", "inspect", "--format", "{{.Config.Image}}", self.engine).decode().strip()

    def stage_release(self, release):
        self.extract_release(release["image"], release)

    def backup(self, old):
        assert not subprocess.run(["docker", "ps", "-q", "--filter", "name=^/" + self.engine + "$"],
                                  check=True, capture_output=True).stdout.strip()
        helper = self.stage / "volume-helper.py"
        shutil.copyfile(MARKETPLACE / "update_volume.py", helper)
        helper.chmod(0o444)
        self.volume("backup", old, self.stage / "volume-before.tar")

    def install(self, release):
        self.verify_files(release)
        self.image = release["image"]
        self.start()
        self.check_engine(self.image, release["version"])
        status = command("docker", "exec", self.engine, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                         "-X", "POST", "http://127.0.0.1:8080/api/v1/management/resume")
        if status != b"409":
            raise RuntimeError("Candidate accepted resume while the update was still being verified.")
        if self.fail:
            command("docker", "exec", self.engine, "python3", "-c", CORRUPT)
            raise RuntimeError("Injected failure following candidate startup.")

    def rollback(self, old, tag):
        self.stop()
        self.volume("restore", old, self.stage / "volume-before.tar")
        self.image = old
        self.start()
        self.check_engine(old, tag)

    def close(self):
        subprocess.run(["docker", "rm", "-fv", self.engine], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        command("docker", "volume", "rm", self.data_volume, self.codex_volume)


def rehearse(old, release, fail):
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        host = CanaryHost(base, old[1], fail)
        try:
            host.prepare()
            assert host.running_version() == old[0]
            if fail:
                host.control("pause")
            save_json(base / "preferences/policy.json", {"channel": "latest", "startUtc": "02:00", "durationMinutes": 60})
            # Promotion is still unsigned at this point. Authentication is tested separately, before the public upload.
            updater = Updater(base, host, clock=lambda: datetime(2026, 12, 1, 2, 10, tzinfo=timezone.utc),
                              find=lambda installed, channel: release["version"], verify=lambda tag, directory: release)
            updater.tick()
            assert not updater.journal.exists(), updater.status
            assert updater.status["phase"] == ("failed" if fail else "updated"), updater.status
            assert host.current_image() == (old[1] if fail else release["image"])
            assert host.running_version() == (old[0] if fail else release["version"])
            control = host.control()
            assert control["paused"] == fail and control["pendingRetries"] == 1, control
            for path, expected in [(DATA + "/config/WORKFLOW.md", WORKFLOW), (DATA + "/config/appsettings.json", "{}\n"),
                                   (CODEX + "/config.toml", "# saved settings\n"), (DATA + "/workspaces/issue-work.txt", "saved\n")]:
                assert command("docker", "exec", host.engine, "cat", path).decode() == expected
            print(f"{old[0]} → {release['version']}: {updater.status['phase']}, retry, settings, worktree and dispatch verified.", flush=True)
        finally:
            host.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--manifest", type=Path)
    mode.add_argument("--fixture-version", help="Stable version of the local image built by pull request CI")
    args = parser.parse_args()
    if args.manifest:
        raw = json.loads(args.manifest.read_bytes())
        release = validate_manifest(raw, raw["version"])
        if release["image"] != args.image:
            raise ValueError("Canary image differs from the published release manifest.")
    else:
        version(args.fixture_version)
        labels = json.loads(command("docker", "image", "inspect", "--format", "{{json .Config.Labels}}", args.image))
        release = {"version": args.fixture_version, "image": args.image, "revision": labels["org.opencontainers.image.revision"],
                   "hostFiles": {name: sha(MARKETPLACE / name) for name in HOST_COMPONENTS}}
    old = previous_image(release["version"])
    command("docker", "pull", "--platform", "linux/amd64", old[1], timeout=900)
    for fail in (False, True):
        rehearse(old, release, fail)


if __name__ == "__main__":
    main()
