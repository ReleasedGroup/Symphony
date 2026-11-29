"""Exercise synthetic intake using only profile modules embedded in a generated ZIP."""
import base64
import gzip
import json
import re
import sys
import zipfile
from pathlib import Path

archive, dest = map(Path, sys.argv[1:])
with zipfile.ZipFile(archive) as z:
    template = json.loads(z.read("mainTemplate.json"))
command = next(r for r in template["resources"] if r["type"].endswith("/runCommands"))
expression = command["properties"]["source"]["script"]
parts = [base64.b64decode(value) for value in re.findall(r"base64ToString\('([A-Za-z0-9+/=]+)'\)", expression)]
payload, = [part for part in parts if b"SYMPHONY_DOCS_PROFILE_B64=" in part]
encoded = re.search(rb"SYMPHONY_DOCS_PROFILE_B64='([A-Za-z0-9+/=]+)'", payload)[1]
files = json.loads(gzip.decompress(base64.b64decode(encoded)))
assert set(files) == {"docs_intake.py", "docs_draft_broker.py", "docs_service.py", "docs_isolation.py"}
dest.mkdir()
for name, contents in files.items():
    (dest / name).write_bytes(base64.b64decode(contents, validate=True))
sys.path.insert(0, str(dest.resolve()))
from docs_intake import candidates
from docs_draft_broker import issue_revision
from test_docs_draft_broker import FakeGitHub

api = FakeGitHub()
labels = template["parameters"]["executionLabels"]["defaultValue"].split(",")
config = dict(githubOwner="example", githubRepo="docs", labels=labels)
def transport(method, path):
    if "/issues?" in path:
        return [api.issue | dict(body="untrusted free text", number=9), api.issue]
    return api(method, path)
selected, = candidates(transport, config, "R1", lambda: True)
assert selected == (1, issue_revision(api.issue))
(dest / "selected.json").write_text(json.dumps(selected))
