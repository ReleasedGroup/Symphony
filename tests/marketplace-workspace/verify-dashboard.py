"""Exercise operator configuration and logs against the packaged host, on its real volumes."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:17835/api/v1/"
ORIGIN = "https://fixture.example.invalid"
PROOF = secrets.token_hex(32)
HEADERS = {"Origin": ORIGIN, "X-Symphony-Options-Proof": PROOF}


def http(path, method="GET", payload=None, headers=HEADERS):
    body = None if payload is None else json.dumps(payload).encode()
    return urlopen(Request(BASE + path, data=body, headers={**headers, "Content-Type": "application/json"},
                           method=method), timeout=12)


def get(path):
    with http(path) as response:
        return json.load(response)


def edit(kind, transform):
    path = "config/" + kind
    original = get(path)
    payload = {"expectedRevision": original["revision"], "text": transform(original["text"])}
    with http(path + "/validate", "POST", payload) as response:
        assert json.load(response)["valid"]
    assert get(path)["revision"] == original["revision"]
    with http(path, "PUT", payload) as response:
        return json.load(response)


@contextmanager
def engine():
    env = {**os.environ, "GITHUB_TOKEN": "synthetic-fixture", "FIXTURE_LEASE_KEY": "synthetic-signing-key-for-a-disposable-fixture",
           "ManagedLease__Enabled": "true", "ManagedLease__InstanceId": "ui-check", "ManagedLease__GenerationId": "ui-check",
           "ManagedLease__SigningKeyReference": "$FIXTURE_LEASE_KEY", "MarketplaceReporting__Origin": ORIGIN,
           "MarketplaceReporting__ProofHash": hashlib.sha256(PROOF.encode()).hexdigest(),
           "MarketplaceReporting__InstalledWorkflowPath": "/config/installed-WORKFLOW.md",
           "MarketplaceReporting__InstalledCodexPath": "/config/installed-codex.toml",
           "MarketplaceReporting__ToolCatalogPath": "/config/tools/tool-catalog.json",
           "SYMPHONY_HOST_SETTINGS": "/var/lib/symphony/config/appsettings.json"}
    proc = subprocess.Popen(["dotnet", "/app/Symphony.dll", "/var/lib/symphony/config/WORKFLOW.md", "--port", "17835"],
                            env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(60):
            if proc.poll() is not None:
                raise RuntimeError("Dashboard host did not start")
            try:
                with http("health") as response:
                    if response.status == 200:
                        break
            except URLError:
                time.sleep(.25)
        else:
            raise RuntimeError("Dashboard did not become healthy")
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=30)


def catalog_with_fixture(text):
    catalog = json.loads(text)
    catalog["mcpServers"]["fixture_docs"] = {"url": "https://docs.example.invalid/mcp", "allowedTools": ["lookup"]}
    return json.dumps(catalog)


def codex_with_fixture(text):
    text = text.replace('web_search = "live"', 'web_search = "cached"')
    text += '\n[mcp_servers.fixture_docs]\nurl = "https://docs.example.invalid/mcp"\nenabled_tools = ["lookup"]\nenabled = false\n'
    path = "config/codex/model-options"
    with http(path, "POST", {"text": text}) as response:
        models = json.load(response)["models"]
    assert models and all(not model["isHidden"] for model in models)
    choices = [model for model in models if model["reasoningEfforts"]]
    selected = next((model for model in choices if not model["isDefault"]), choices[0])
    levels = [level["effort"] for level in selected["reasoningEfforts"]]
    effort = next((level for level in levels if level != selected["defaultReasoningEffort"]), levels[0])
    selection = {"model": selected["model"], "reasoningEffort": effort}
    with http(path, "POST", {"text": text, "selection": selection}) as response:
        draft = json.load(response)["text"]
    assert tomllib.loads(draft) == {**tomllib.loads(text), "model": selected["model"], "model_reasoning_effort": effort}
    return draft


def verify():
    with engine():
        for route, method, payload in (("config/codex", "GET", None), ("logs/export", "GET", None),
                                       ("config/codex/model-options", "POST", {"text": ""})):
            try:
                http(route, method, payload, headers={}).close()
                raise AssertionError("Operator proof required")
            except HTTPError as error:
                assert error.code == 403
        assert set(get("config")) == {"codex", "host", "tools"}
        edit("tools", catalog_with_fixture)
        codex = edit("codex", codex_with_fixture)
        assert Path(os.environ["CODEX_HOME"], "config.toml").read_text() == codex["text"]
        rejected = {"text": codex["text"].replace("shell_tool = false", "shell_tool = true"), "expectedRevision": codex["revision"]}
        try:
            http("config/codex", "PUT", rejected).close()
            raise AssertionError("Worker policy was changed")
        except HTTPError as error:
            assert error.code == 400
        start = get("logs")["cursor"]
        with http(f"logs/stream?after={start}&q=configuration_saved") as stream:
            assert stream.headers.get_content_type() == "text/event-stream"
            host = edit("host", lambda text: text.replace('"LeaseTtlSeconds": 900', '"LeaseTtlSeconds": 345'))
            for line in stream:
                if line.startswith(b"data:"):
                    event = json.loads(line[5:])
                    if "host" in event["message"]:
                        break
            else:
                raise AssertionError("Host edit did not arrive on the stream")
        with http("logs/export?q=configuration_saved&level=Information") as response:
            assert response.headers.get_content_type() == "application/x-ndjson"
            records = [json.loads(line) for line in response]
            assert event["id"] in [row["id"] for row in records]
    with engine():
        assert get("config/codex")["revision"] == codex["revision"]
        assert get("config/host")["revision"] == host["revision"]
        assert get("runtime")["orchestration"]["leaseTtlSeconds"] == 345
    print("Operator gateway, catalog and Codex saves, worker policy, host restart, live SSE and NDJSON export passed.")


if __name__ == "__main__":
    verify()
