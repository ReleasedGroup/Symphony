#!/usr/bin/env python3
"""One resumable Marketplace update tick. The systemd timer also runs recovery after a reboot."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
from urllib.error import HTTPError

from credential_rotation import CredentialRotation
from update_feed import REGISTRY, PendingPromotion, authenticate, discover, version
from update_host import RECORD, MarketplaceHost, save_json

BASE = Path("/var/lib/symphony-marketplace/updates")
LOCK = "/run/symphony-release-upgrade.lock"
DEFAULT = {"channel": "manual", "startUtc": "02:00", "durationMinutes": 120}
DURATIONS = (60, 120, 240, 360)


def now():
    return datetime.now(timezone.utc)


def policy(path):
    # The engine can write this one preference directory. Never follow links or read devices.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError("Invalid update preference file.")
        data = json.loads(file.read(4097))
    if (not isinstance(data, dict) or set(data) != set(DEFAULT) or data["channel"] not in ("manual", "latest", "patch")
            or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", data["startUtc"])
            or type(data["durationMinutes"]) is not int or data["durationMinutes"] not in DURATIONS):
        raise ValueError("Invalid update channel or maintenance window.")
    return data


def window(settings, at):
    hour, minute = map(int, settings["startUtc"].split(":"))
    start = at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start > at:
        start -= timedelta(days=1)
    end = start + timedelta(minutes=settings["durationMinutes"])
    return (start, end) if at < end else (start + timedelta(days=1), end + timedelta(days=1))


def load(path, fallback):
    return json.loads(path.read_bytes()) if path.exists() else fallback


def error_message(error):
    if isinstance(error, HTTPError):
        return f"GitHub release request returned HTTP {error.code}."
    if isinstance(error, (ValueError, RuntimeError)):
        return str(error)[:240]
    return f"The updater could not complete this step ({type(error).__name__})."


class Updater:
    def __init__(self, base, host, clock=now, find=discover, verify=authenticate):
        self.base, self.host, self.clock = base, host, clock
        self.find, self.verify = find, verify
        self.private = base / "private"
        self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.journal = self.private / "transaction.json"
        self.cache = self.private / "discovery.json"
        self.status_file = base / "public/status.json"
        self.dispatch_hold = base / "public/switch-in-progress"
        self.status = load(self.status_file, {"phase": "idle"})

    def report(self, phase, message, **fields):
        if (phase, message) != (self.status.get("phase"), self.status.get("message")):
            print(f"{phase}: {message}", flush=True)
        self.status.update(phase=phase, message=message, **fields)
        save_json(self.status_file, self.status, 0o644)

    def mark(self, tx, phase):
        tx["phase"] = phase
        save_json(self.journal, tx)

    def finish(self, tx, outcome, message):
        tx["result"] = {"version": tx["release"]["version"], "outcome": outcome, "message": message,
                        "at": self.clock().isoformat()}
        self.mark(tx, "restoring-dispatch")
        self.restore_dispatch(tx)

    def restore_dispatch(self, tx):
        # Persist the decision before resuming. A retry after resume must never roll back new work.
        self.dispatch_hold.unlink(missing_ok=True)
        state = self.host.control()
        own_pause = not tx["priorPaused"] and state["updatedAtUtc"] == tx.get("pauseRevision")
        if own_pause and state["paused"]:
            if self.host.control("resume")["paused"]:
                raise RuntimeError("Waiting to restore the previous dispatch state.")
        result = tx["result"]
        installed = self.host.running_version()
        self.report(result["outcome"], result["message"], lastResult=result, installedVersion=installed,
                    availableVersion=None if installed == result["version"] else result["version"], activeRuns=None)
        self.journal.unlink()

    def recover(self, tx):
        self.report("recovering", "Recovering the previous installation while dispatch is paused.")
        if tx["phase"] == "switching":
            self.host.rollback(tx["oldImage"], tx["oldVersion"])
            self.finish(tx, "failed", tx.get("failure", "An interrupted upgrade was rolled back."))
        else:
            self.host.start()
            self.host.healthy(tx["oldImage"], tx["oldVersion"], require_pause=False)
            reason = tx.get("failure", "Backup was interrupted.")
            self.finish(tx, "deferred", f"{reason} The previous release is healthy. Retrying in the next window.")

    def advance(self, tx):
        phase = tx["phase"]
        if phase == "restoring-dispatch":
            self.report(phase, "Restoring the instance’s previous dispatch state.")
            self.restore_dispatch(tx)
            return
        if phase in ("switching", "backing-up"):
            self.recover(tx)
            return
        state = self.host.control()
        if phase == "requesting-pause" and state["paused"]:
            # The previous tick may have lost the response after its durable pause intent.
            tx["pauseRevision"] = state["updatedAtUtc"]
            self.mark(tx, "draining")
            phase = "draining"
        if not self.can_switch(tx):
            self.finish(tx, "deferred", "The maintenance window ended or the update policy changed. The current release is still running.")
            return
        if phase in ("pausing", "requesting-pause"):
            if state["paused"] and not tx["priorPaused"]:
                # No request was sent by this updater.
                self.finish(tx, "deferred", "Dispatch changed before the updater confirmed its pause.")
                return
            if not state["paused"] and state["updatedAtUtc"] == tx["priorRevision"]:
                self.mark(tx, "requesting-pause")
                state = self.host.control("pause")
            elif state["updatedAtUtc"] != tx["priorRevision"]:
                self.finish(tx, "deferred", "An operator changed dispatch before the drain.")
                return
            tx["pauseRevision"] = state["updatedAtUtc"]
            self.mark(tx, "draining")
        if not state["paused"] or state["updatedAtUtc"] != tx["pauseRevision"]:
            self.finish(tx, "deferred", "An operator changed dispatch during the drain. The upgrade was deferred.")
            return
        if state["activeRuns"] or not state["quiescent"]:
            self.report("draining", "Waiting for issue workers and cleanup to finish.", activeRuns=state["activeRuns"])
            return
        if self.clock() >= datetime.fromisoformat(tx["windowEnd"]):
            self.finish(tx, "deferred", "The maintenance window closed before the switch.")
            return
        self.report("updating", "Backing up the instance and installing the verified release.", activeRuns=0)
        try:
            self.mark(tx, "backing-up")
            save_json(self.dispatch_hold, True, 0o444)
            self.host.stop()
            self.host.backup(tx["oldImage"])
            switch = self.can_switch(tx)
            if switch:
                self.mark(tx, "switching")
                self.host.install(tx["release"])
            else:
                self.host.start()
                self.host.healthy(tx["oldImage"], tx["oldVersion"])
        except Exception as error:
            tx["failure"] = error_message(error)
            self.mark(tx, tx["phase"])
            self.recover(tx)
            return
        if switch:
            self.finish(tx, "updated", "Release installed and engine health verified.")
        else:
            self.finish(tx, "deferred", "The window closed or policy changed during backup. The previous release is healthy.")

    def can_switch(self, tx):
        try:
            return (self.clock() < datetime.fromisoformat(tx["windowEnd"])
                    and policy(self.base / "preferences/policy.json") == tx["policy"])
        except (OSError, ValueError, TypeError):
            return False

    def candidate(self, installed, channel, at):
        cached = load(self.cache, {})
        if (cached.get("installed") == installed and cached.get("channel") == channel
                and at < datetime.fromisoformat(cached["checkAfter"])):
            if cached.get("pending"):
                raise PendingPromotion(cached["error"])
            if "error" in cached:
                raise RuntimeError(cached["error"])
            return cached["release"]
        self.status.update(lastCheckedAt=at.isoformat(), availableVersion=None)
        try:
            tag = self.find(installed, channel)
            release = self.verify(tag, self.private) if tag else None
        except Exception as error:
            save_json(self.cache, {"installed": installed, "channel": channel, "error": error_message(error),
                                   "pending": isinstance(error, PendingPromotion),
                                   "checkAfter": (at + timedelta(minutes=10)).isoformat()})
            raise
        save_json(self.cache, {"installed": installed, "channel": channel, "release": release,
                               "checkAfter": (at + timedelta(hours=1)).isoformat()})
        self.status.update(lastCheckedAt=at.isoformat(), availableVersion=tag)
        return release

    def tick(self):
        tx = load(self.journal, None)
        if tx:
            self.advance(tx)
            return
        settings = policy(self.base / "preferences/policy.json")
        installed, at = self.host.running_version(), self.clock()
        old_image = self.host.current_image()
        version(installed)
        start, end = window(settings, at)
        self.status.update(installedVersion=installed, activeRuns=None)
        try:
            release = self.candidate(installed, settings["channel"], at)
        except PendingPromotion as error:
            self.report("pending-release", str(error), availableVersion=None)
            return
        self.status["availableVersion"] = release["version"] if release else None
        last = self.status.get("lastResult") or {}
        if release and last.get("outcome") == "failed" and last.get("version") == release["version"]:
            self.report("failed", "This release failed verification during installation. Waiting for a newer release.")
            return
        if not release or settings["channel"] == "manual" or at < start:
            self.report("available" if release else "idle", "A verified stable release is available." if release else "The instance is up to date.")
            return
        if (last.get("outcome") == "deferred" and last.get("version") == release["version"]
                and datetime.fromisoformat(last["at"]) >= start):
            self.report("deferred", last["message"])
            return
        self.report("staging", "Downloading and checking the release while workers continue.")
        self.host.stage_release(release)
        if self.clock() >= end or policy(self.base / "preferences/policy.json") != settings:
            self.report("available", "Release verified. Waiting for the next maintenance window.")
            return
        state = self.host.control()
        tx = {"release": release, "oldVersion": installed, "oldImage": old_image, "priorPaused": state["paused"],
              "priorRevision": state["updatedAtUtc"],
              "policy": settings, "windowEnd": end.isoformat()}
        self.mark(tx, "pausing")
        self.advance(tx)


def main():
    os.umask(0o077)
    with open(LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        host = MarketplaceHost(BASE / "private/stage")
        try:
            if CredentialRotation().advance(host):
                return 0
        except Exception:
            print("Credential maintenance will retry from its recorded state.", file=sys.stderr)
            return 1
        if not load(RECORD, {}).get("symphonyImage", "").startswith(REGISTRY + "@sha256:"):
            return 0
        app = Updater(BASE, host)
        try:
            app.tick()
        except Exception as error:
            message = error_message(error)
            app.report("recovering" if app.journal.exists() else "check-failed", message)
            print(message, file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
