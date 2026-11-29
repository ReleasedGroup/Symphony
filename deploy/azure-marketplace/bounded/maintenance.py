"""Offline fixed-action executor. The caller supplies a freshly fetched issue snapshot."""
import hashlib
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import json
import sqlite3

ACTION = "count-markdown-checkboxes"
FIELDS = {"instance", "generation", "epoch", "repository_id", "issue_id",
          "revision", "action", "issued", "expires"}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def revision(snapshot):
    # Include tracker update time to detect an edit followed by a revert.
    return hashlib.sha256(encode(snapshot)).hexdigest()


def execute(database, public_key, grant, signature, snapshot, instance, generation, epoch, clock):
    """Return an idempotent report for human review. Never call a shell or tracker."""
    if not isinstance(public_key, Ed25519PublicKey) or set(grant) != FIELDS:
        raise ValueError("invalid grant")
    message = b"symphony/offline-maintenance/v1\0" + encode(grant)
    try:
        public_key.verify(signature, message)
    except InvalidSignature as error:
        raise ValueError("invalid signature") from error
    grant_id = hashlib.sha256(message).digest()
    if (grant["instance"], grant["generation"], grant["epoch"]) != (instance, generation, epoch):
        raise ValueError("stale grant")
    if (type(epoch) is not int or epoch < 1 or type(grant["epoch"]) is not int
            or grant["action"] != ACTION or grant["repository_id"] != snapshot["repository_id"]
            or grant["issue_id"] != snapshot["issue_id"] or grant["revision"] != revision(snapshot)):
        raise ValueError("scope mismatch")
    issued, expires = grant["issued"], grant["expires"]
    if type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= 60:
        raise ValueError("invalid validity period")
    with sqlite3.connect(database) as db:
        db.execute("BEGIN IMMEDIATE")
        if not issued <= clock() < expires:
            raise ValueError("inactive grant")
        db.execute("CREATE TABLE IF NOT EXISTS reports (grant_id BLOB PRIMARY KEY, report TEXT NOT NULL)")
        previous = db.execute("SELECT report FROM reports WHERE grant_id=?", (grant_id,)).fetchone()
        if previous:
            return json.loads(previous[0])
        lines = snapshot["body"].splitlines()
        report = {"review_required": True,
                  "checked": sum(line.lower().startswith("- [x] ") for line in lines),
                  "unchecked": sum(line.startswith("- [ ] ") for line in lines)}
        if clock() >= expires:
            raise ValueError("expired during execution")
        db.execute("INSERT INTO reports VALUES (?,?)", (grant_id, encode(report).decode()))
        return report
