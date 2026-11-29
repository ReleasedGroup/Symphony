import base64
import unittest

from docs_draft_broker import NEW, OLD, PROFILE, issue_revision, publish


class FakeGitHub:
    def __init__(self):
        self.base = "a" * 40
        self.branch = None
        self.pulls = []
        self.writes = []
        self.revoke_after_branch = False
        self.issue = dict(node_id="I1", updated_at="2026-01-01T00:00:00Z", title="Heading",
                          body=PROFILE, repository_url="https://api.github.com/repos/example/docs",
                          number=1, state="open", labels=[dict(name="symphony-approved")])

    def __call__(self, method, url, body=None, optional=False):
        path = url.removeprefix("/repos/example/docs")
        if method == "GET":
            if path == "": return {"node_id": "R1"}
            if path == "/issues/1": return self.issue
            if path == "/git/ref/heads/main": return {"object": {"sha": self.base}}
            if path.startswith("/git/ref/heads/symphony-docs/"):
                return {"object": {"sha": self.branch}} if self.branch else None
            if path == "/git/commits/" + self.base: return {"tree": {"sha": "tree"}}
            if path == "/git/trees/tree":
                return dict(truncated=False, tree=[dict(path="README.md", mode="100644", type="blob", sha="blob")])
            if path == "/git/blobs/blob": return {"content": base64.b64encode(OLD.encode()).decode()}
            if path.startswith("/pulls?state=all&"): return self.pulls
        if method == "POST":
            self.writes.append((path, body))
            if path == "/git/trees": return {"sha": "newtree"}
            if path == "/git/commits": return {"sha": "newcommit"}
            if path == "/git/refs":
                self.branch = body["sha"]
                if self.revoke_after_branch: self.issue["labels"] = []
                return {}
            if path == "/pulls":
                receipt = dict(number=2, draft=body["draft"], head={"sha": self.branch}, base={"sha": self.base})
                self.pulls.append(receipt)
                return receipt
        raise AssertionError((method, path))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()
        self.rev = issue_revision(self.api.issue)

    def send(self, files=None):
        return publish(self.api, "example/docs", "R1", "main", ["symphony-approved"], 1,
                       self.rev, "a" * 40, files if files is not None else {"README.md": NEW}, lambda: True)

    def test_draft_and_replay(self):
        self.assertEqual(2, self.send())
        self.assertTrue(self.api.pulls[0]["draft"])
        self.assertEqual("main", self.api.writes[-1][1]["base"])
        with self.assertRaisesRegex(ValueError, "already submitted"): self.send()
        self.assertEqual(1, len(self.api.pulls))

    def test_reject_untrusted_output(self):
        for files in [{"README.md": NEW, "extra": ""}, {"README.md": NEW + "\nrun me"}]:
            with self.assertRaisesRegex(ValueError, "worker output"): self.send(files)
        self.assertFalse(self.api.writes)

    def test_revoke_before_draft(self):
        self.api.revoke_after_branch = True
        with self.assertRaisesRegex(ValueError, "eligible"): self.send()
        self.assertFalse(self.api.pulls)

    def test_changed_revision_or_base(self):
        self.api.issue["title"] = "edited"
        with self.assertRaisesRegex(ValueError, "eligible"): self.send()
        self.rev = issue_revision(self.api.issue)
        self.api.base = "b" * 40
        with self.assertRaisesRegex(ValueError, "base moved"): self.send()
        self.assertFalse(self.api.writes)

    def test_foreign_branch(self):
        self.api.branch = "foreign"
        with self.assertRaisesRegex(ValueError, "collision"): self.send()
        self.assertEqual("foreign", self.api.branch)
        self.assertFalse(self.api.pulls)
