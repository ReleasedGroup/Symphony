"""Exercise synthetic intake using the host modules extracted from the tested release image."""
import json
import sys
import zipfile
from pathlib import Path

archive, dest = map(Path, sys.argv[1:])
with zipfile.ZipFile(archive) as z:
    template = json.loads(z.read("mainTemplate.json"))
for name in ("docs_intake.py", "docs_draft_broker.py", "docs_service.py", "docs_isolation.py", "bootstrap.sh"):
    assert (dest / name).is_file(), name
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
# The general queue must not authorize the opt-in documentation worker.
try:
    list(candidates(transport, config, "R1", lambda: True))
except ValueError as exc:
    assert str(exc) == "incomplete operator approval"
else:
    raise AssertionError("default execution labels authorized documentation intake")

# Match the explicitly approved, synthetic configuration in test-installed-socket.sh.
config["labels"] = ["symphony-approved"]
selected, = candidates(transport, config, "R1", lambda: True)
assert selected == (1, issue_revision(api.issue))
(dest / "selected.json").write_text(json.dumps(selected))
