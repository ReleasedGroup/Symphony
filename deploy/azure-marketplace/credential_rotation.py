"""Authenticated VM-side credential rotation. Durable state contains only version references and receipts."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from credential_vault import CredentialVault, FIELDS, RotationError, VERSION, secret_base, version_of
from update_host import RECORD, save_json

STATE = Path("/var/lib/symphony-marketplace/credentials")
UPDATES = STATE.parent / "updates"
LOCK = "/run/symphony-release-upgrade.lock"
PROOF = Path("/run/symphony-credential-gateway/proof-hash")
TERMINAL = {"applied", "failed"}
PUBLIC = ("id", "credential", "phase", "message", "updatedAt", "activeRuns")


def read(path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def public(job):
    return {key: job[key] for key in PUBLIC if key in job} if job else None


@contextmanager
def maintenance_lock():
    with open(LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RotationError(409, "Another Marketplace maintenance operation is in progress. Refresh and retry.") from None
        yield


class CredentialRotation:
    def __init__(self, state=STATE, updates=UPDATES, record=RECORD):
        self.state, self.updates, self.record = state, updates, record
        self.job = state / "operation.json"
        self.pins = state / "versions.json"
        self.active = state / "active.json"
        self.hold = updates / "public/credential-switch-in-progress"

    def status(self):
        record, active = read(self.record), read(self.active, {})
        slots = []
        for kind, field in FIELDS.items():
            uri = record.get(field)
            base = secret_base(uri) if uri else None
            current = version_of(active[field], base) if base and field in active else None
            slots.append({"id": kind, "configured": bool(base), "vaultSecret": base, "currentVersion": current})
        return {"supported": True, "credentials": slots, "operation": public(read(self.job))}

    def mark(self, job, phase, message, **changes):
        job.update(phase=phase, message=message, updatedAt=datetime.now(timezone.utc).isoformat(), **changes)
        save_json(self.job, job)

    def finish(self, job, outcome, message):
        self.mark(job, outcome, message)
        save_json(self.state / "receipts" / job["id"], public(job))

    def pin(self, job, version):
        pins = read(self.pins, {})
        pins[FIELDS[job["credential"]]] = job["base"] + "/" + version
        save_json(self.pins, pins)

    def submit(self, request, vault):
        required = {"action", "credential", "requestId", "expectedVersion", "mode"}
        mode, kind, key = (request.get(k) for k in ("mode", "credential", "requestId"))
        if not isinstance(kind, str) or kind not in FIELDS or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
            raise RotationError(400, "Choose an installed credential and a valid rotation request.")
        if mode not in ("value", "stored") or set(request) != required | ({"value"} if mode == "value" else {"version"}):
            raise RotationError(400, "Choose a replacement value or a stored Key Vault version.")
        previous = read(self.job)
        receipt = public(previous) if previous and previous["id"] == key else read(self.state / "receipts" / key)
        if receipt:
            if receipt["credential"] != kind:
                raise RotationError(409, "That request ID belongs to another credential.")
            return receipt
        if (previous and previous["phase"] not in TERMINAL) or (self.updates / "private/transaction.json").exists():
            raise RotationError(409, "Another Marketplace maintenance operation is in progress. Refresh and retry.")
        slot = next(row for row in self.status()["credentials"] if row["id"] == kind)
        old = slot["currentVersion"]
        if not old or request["expectedVersion"] != old:
            raise RotationError(409, "The active credential version changed or is unavailable. Refresh before rotating.")
        version = request.get("version")
        if mode == "stored" and (not isinstance(version, str) or version and not VERSION.fullmatch(version)):
            raise RotationError(400, "Enter the 32-character Key Vault version ID or leave it empty for the latest.")
        if previous:  # A reboot could have interrupted finish() between the journal and its receipt.
            receipt_path = self.state / "receipts" / previous["id"]
            if not receipt_path.exists():
                save_json(receipt_path, public(previous))
        job = {"id": key, "credential": kind, "base": slot["vaultSecret"], "previousVersion": old}
        self.mark(job, "preparing", "Checking the replacement credential.")
        try:
            if mode == "value":
                value = request["value"]
                vault.verify(kind, value)
                # Establish the rollback pin before SET creates a new latest version for a versionless installation.
                earlier_pins = read(self.pins, {})
                self.pin(job, old)
                try:
                    candidate = vault.store(job["base"], value)
                except RotationError as error:
                    if error.status == 403:  # Key Vault definitively rejected the write.
                        save_json(self.pins, earlier_pins)
                    raise
                _, stored = vault.read(job["base"], candidate)
                if stored != value:
                    raise RotationError(502, "The stored Key Vault version could not be confirmed.")
            else:
                candidate, value = vault.read(job["base"], version)
                if candidate == old:
                    raise RotationError(409, "That Key Vault version is already active.")
                vault.verify(kind, value)
                self.pin(job, old)
            self.mark(job, "queued", "Credential verified. Waiting for the instance to drain.", candidate=candidate)
        except RotationError as error:
            self.finish(job, "failed", str(error))
            raise
        return public(job)

    def is_healthy(self, host, job, version):
        actual = read(self.active, {}).get(FIELDS[job["credential"]], "")
        if actual.lower() != job["base"] + "/" + version:
            return False
        try:
            host.require_ready()
            state = host.control()
            return host.api("health").strip() == b"Healthy" and state["paused"] and state["quiescent"]
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return False

    def restart(self, host, job, version):
        self.pin(job, version)
        host.stop()
        host.start()
        if not self.is_healthy(host, job, version):
            raise RuntimeError("Credential activation health check failed.")

    def restore(self, job, host, outcome, message):
        self.mark(job, "restoring", "Restoring the previous dispatch state.", outcome=outcome, result=message)
        self.hold.unlink(missing_ok=True)
        state = host.control()
        if not job["priorPaused"] and state["paused"] and state["updatedAtUtc"] == job.get("pauseRevision"):
            if host.control("resume")["paused"]:
                raise RuntimeError("Could not restore dispatch.")
        self.finish(job, outcome, message)

    def advance(self, host):
        """Called under the same host lock as release updates. A pending operation owns the next tick."""
        job = read(self.job)
        if not job or job["phase"] in TERMINAL:
            return False
        phase = job["phase"]
        if phase == "preparing":
            self.finish(job, "failed", "Verification was interrupted. Check the secret’s version history before retrying.")
            return True
        if phase == "restoring":
            self.restore(job, host, job["outcome"], job["result"])
            return True
        if phase in ("queued", "pausing", "draining"):
            state = host.control()
            if phase == "queued":
                self.mark(job, "pausing", "Pausing new dispatch.", priorPaused=state["paused"], priorRevision=state["updatedAtUtc"])
            if job["phase"] == "pausing":
                if not state["paused"]:
                    if state["updatedAtUtc"] != job["priorRevision"]:
                        self.finish(job, "failed", "Dispatch changed before rotation. The active credential was retained.")
                        return True
                    state = host.control("pause")
                self.mark(job, "draining", "Waiting for active workers and cleanup.", pauseRevision=state["updatedAtUtc"])
            if state["activeRuns"] or not state["quiescent"]:
                if state["paused"] and state["updatedAtUtc"] == job["pauseRevision"]:
                    self.mark(job, "draining", "Waiting for active workers and cleanup.", activeRuns=state["activeRuns"])
                    return True
            save_json(self.hold, True, 0o444)
            state = host.control()
            if not state["paused"] or state["updatedAtUtc"] != job["pauseRevision"]:
                self.restore(job, host, "failed", "Dispatch changed during rotation. The active credential was retained.")
                return True
            if state["activeRuns"] or not state["quiescent"]:
                return True
            self.mark(job, "switching", "Restarting Symphony and checking the active Key Vault version.", activeRuns=0)
            try:
                self.restart(host, job, job["candidate"])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self.mark(job, "rollback", "Restoring the previous credential and checking instance health.")
        if job["phase"] == "switching" and self.is_healthy(host, job, job["candidate"]):
            self.restore(job, host, "applied", "The replacement credential is active.")
            return True
        # An interrupted switch can leave either version running. Recover the exact previously loaded version.
        self.mark(job, "rollback", "Restoring the previous credential and checking instance health.")
        self.pin(job, job["previousVersion"])
        if not self.is_healthy(host, job, job["previousVersion"]):
            self.restart(host, job, job["previousVersion"])
        self.restore(job, host, "failed", "Activation failed. Symphony restored the previous credential.")
        return True


def wake_worker():
    # The persistent timer handles a lost wake-up or VM reboot.
    try:
        subprocess.run(["systemctl", "start", "--no-block", "symphony-updates.service"], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def handle(frame):
    request = json.loads(frame)
    if not isinstance(request, dict):
        raise RotationError(400, "Invalid credential request.")
    proof = request.pop("proof", "")
    if (not isinstance(proof, str) or not re.fullmatch(r"[a-f0-9]{64}", proof)
            or not hmac.compare_digest(hashlib.sha256(proof.encode()).hexdigest(), PROOF.read_text().strip())):
        raise RotationError(403, "Use the authenticated operator dashboard.")
    rotation = CredentialRotation()
    if request == {"action": "status"}:
        return 200, rotation.status()
    if request.get("action") != "rotate":
        raise RotationError(400, "Invalid credential request.")
    with maintenance_lock():
        receipt = rotation.submit(request, CredentialVault(read(RECORD)))
    if receipt["phase"] not in TERMINAL:
        wake_worker()
    return 202, {"operation": receipt}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        frame = sys.stdin.buffer.readline(16385)
        if len(frame) > 16384 or not frame.endswith(b"\n"):
            raise RotationError(400, "Invalid credential request.")
        status, body = handle(frame)
    except RotationError as exc:
        status, body = exc.status, {"error": {"message": str(exc)}}
    except Exception:
        # Neither request bodies, bearer tokens nor provider responses belong in HTTP errors or system logs.
        status, body = 503, {"error": {"message": "The credential service is unavailable. Refresh its status before retrying."}}
    print(json.dumps({"status": status, "body": body}), flush=True)
