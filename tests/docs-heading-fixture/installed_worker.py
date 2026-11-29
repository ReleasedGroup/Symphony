"""Exercise packaged socket handler + actual built image. Replace only outbound model HTTPS and image lookup."""
import io
import json
import os
import runpy
import subprocess
import sys
from unittest.mock import patch

import docs_isolation as worker
from docs_draft_broker import PROFILE, issue_revision, publish
from test_docs_draft_broker import FakeGitHub

image = sys.argv[1]
pin = "ghcr.io/releasedgroup/symphony-marketplace@sha256:" + "a" * 64
real_run = subprocess.run
calls = []


def docker(argv, **kwargs):
    if pin in argv:
        argv = [image if arg == pin else arg for arg in argv]
    if argv[:2] == ["docker", "run"]:
        argv[2:2] = ["-e", "SYMPHONY_SYNTHETIC_DIAGNOSTICS=1"]
        kwargs["stderr"] = sys.stderr
    return real_run(argv, **kwargs)


class SyntheticModel:
    def __init__(self, host, timeout):
        assert host == "api.openai.com"

    def request(self, method, path, body, headers):
        assert (method, path) == ("POST", "/v1/responses")
        assert headers["Authorization"] == "Bearer synthetic-model-only"
        payload = json.loads(body)
        assert "synthetic-publisher-only" not in body
        tools = {item.get("name") for item in payload.get("tools", [])}
        calls.append(tools)
        for record in payload.get("input", []):
            if isinstance(record, dict) and record.get("type") == "function_call_output":
                result = str(record.get("output", "")).lower()
                markers = [word for word in ("operation not permitted", "permission denied", "namespace",
                           "bubblewrap", "bwrap", "sandbox", "exit code 0", "exit code 1", "read-only")
                           if word in result]
                print("Synthetic model received local tool outcome indicators:", markers, file=sys.stderr, flush=True)
        events = []
        def event(kind, **fields):
            events.append({"type": kind, **fields})
        rid = "resp_fixture_" + str(len(calls))
        event("response.created", response={"id": rid})
        if len(calls) == 1:
            if "exec_command" not in tools:
                raise AssertionError("fixture requires the existing exec_command tool")
            item = dict(type="function_call", id="fc_fixture", call_id="call_fixture",
                        name="exec_command", arguments=json.dumps({"cmd":
                        "test -z \"$GITHUB_TOKEN$GH_TOKEN$OPENAI_API_KEY\" && "
                        "test ! -e /var/run/docker.sock && test ! -e /run/symphony-docs-publisher/token && "
                        "test \"$(ls /sys/class/net)\" = lo && "
                        "sed -i 's/^## Instalation$/## Installation/' README.md"}))
            event("response.output_item.added", output_index=0, item=item)
            event("response.output_item.done", output_index=0, item=item)
        event("response.completed", response={"id": rid, "status":"completed", "output":[],
              "usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}})
        self.data = io.BytesIO(b"".join(("data: " + json.dumps(e) + "\n\n").encode() for e in events))

    def getresponse(self):
        self.data.status = 200
        self.data.getheader = lambda *args: "text/event-stream"
        return self.data

    def close(self):
        pass


if len(sys.argv) == 3 and sys.argv[2] == "--socket":
    with patch.object(worker.http.client, "HTTPSConnection", SyntheticModel), patch.object(worker.subprocess, "run", docker):
        runpy.run_path(worker.__file__, run_name="__main__")
else:
    import docs_service
    import socket
    def call(payload):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(docs_service.SOCKET)
            return docs_service.request(s, payload)
    assert call({"preflight": PROFILE}) == {"ready": PROFILE}
    files = call({"profile": PROFILE, "readme":"## Instalation"})
    api = FakeGitHub()
    assert publish(api, "example/docs", "R1", "main", ["symphony-approved"], 1, issue_revision(api.issue),
                   api.base, files, lambda: True) == 2
    assert api.pulls[0]["draft"]
