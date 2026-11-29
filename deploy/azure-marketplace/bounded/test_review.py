from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from maintenance import encode, execute, revision
from review import approved_grant, preview_form
from tracker import GitHubIssues


class ReviewTests(unittest.TestCase):
    def test_synthetic_preview_approval_and_report(self):
        reader = GitHubIssues("example", "fixture", ["approved"], "fixture")
        url = "https://api.github.com/repos/example/fixture"
        repo = dict(url=url, node_id="R")
        issue = dict(number=1, url=url + "/issues/1", repository_url=url, node_id="I",
                     title="<script>", state="open", updated_at="t", body="- [ ] check",
                     labels=[dict(name="approved")])
        with patch.object(reader, "_get", side_effect=[repo, issue] * 3):
            snapshot = reader.read(1)
            form = preview_form("example/fixture", snapshot, 140, "fixture")
            self.assertIn("&lt;script&gt;", form)
            self.assertIn(revision(snapshot), form)
            grant = approved_grant(reader, 1, revision(snapshot), "i", "g", 3, 140, 100)
            key = Ed25519PrivateKey.generate()
            signature = key.sign(b"symphony/offline-maintenance/v1\0" + encode(grant))
            dispatch_snapshot = reader.recheck(1, grant["revision"])
        with tempfile.TemporaryDirectory() as temp, patch("socket.socket", side_effect=AssertionError), \
                patch("subprocess.Popen", side_effect=AssertionError), patch("os.system", side_effect=AssertionError):
            report = execute(Path(temp) / "reports", key.public_key(), grant, signature, dispatch_snapshot,
                             "i", "g", 3, lambda: 110)
            self.assertEqual(report, dict(review_required=True, checked=0, unchecked=1))
