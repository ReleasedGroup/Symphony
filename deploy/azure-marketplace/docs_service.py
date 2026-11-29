"""One bounded publication poll; run periodically by the packaged systemd timer."""
import base64
import json
import os
from pathlib import Path
import socket
import struct
import time
from urllib.parse import quote

from docs_draft_broker import GitHub, OLD, PROFILE, issue_revision, publish
from docs_intake import candidates

APPROVAL = Path("/etc/symphony-docs-approved-repository")
SOCKET = "/run/symphony-docs-isolation/worker.sock"


def worker_channel():
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(70)
        conn.connect(SOCKET)
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != 0:
            raise PermissionError("untrusted isolation service")
        return conn
    except BaseException:
        conn.close()
        raise


def request(conn, payload):
    conn.sendall(json.dumps(payload).encode() + b"\n")
    with conn.makefile("rb") as reader:
        data = reader.readline(2**21)
    if not data.endswith(b"\n"):
        raise ValueError("invalid isolation response")
    return json.loads(data)


def main():
    if not APPROVAL.exists():
        return
    approval = APPROVAL.read_bytes()
    repo_id = approval.decode().strip()
    creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
    config = json.loads((creds / "config").read_text())
    token = (creds / "publisher").read_text().strip()
    if not token or not repo_id:
        raise ValueError("publisher credential or repository approval missing")
    repo = config["githubOwner"] + "/" + config["githubRepo"]
    base = config["baseBranch"]
    root = "/repos/" + repo
    api = GitHub(token)
    def enabled():
        return APPROVAL.exists() and APPROVAL.read_bytes() == approval
    # Verify broker and isolation availability before submitting any job.
    if api("GET", root)["node_id"] != repo_id:
        raise ValueError("repository approval mismatch")
    with worker_channel() as conn:
        if request(conn, {"preflight": PROFILE}) != {"ready": PROFILE}:
            raise ValueError("isolated model transport unavailable")
    for number, rev in candidates(api, config, repo_id, enabled):
        deadline = time.monotonic() + 90
        def authorized():
            return time.monotonic() < deadline and enabled()
        base_sha = api("GET", root + "/git/ref/heads/" + quote(base, safe="/"))["object"]["sha"]
        query = f"/pulls?state=all&head={quote(repo.split('/')[0] + ':symphony-docs/' + str(number) + '-' + rev, safe='')}&base={quote(base, safe='')}"
        if api("GET", root + query):
            continue
        blob = api("GET", root + "/contents/README.md?ref=" + base_sha)
        if blob["type"] != "file" or blob["path"] != "README.md" or blob["size"] > 262144:
            continue
        source = base64.b64decode(blob["content"]).decode()
        if source.split("\n").count(OLD) != 1:
            continue
        issue = api("GET", f"{root}/issues/{number}")
        if issue["state"] != "open" or issue_revision(issue) != rev or not authorized():
            continue
        with worker_channel() as conn:
            files = request(conn, {"profile": PROFILE, "readme": source})
        publish(api, repo, repo_id, base, config["labels"], number, rev, base_sha, files, authorized)


if __name__ == "__main__":
    main()
