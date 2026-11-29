import unittest
from docs_draft_broker import issue_revision
from docs_intake import candidates
from test_docs_draft_broker import FakeGitHub


class IntakeTests(unittest.TestCase):
    def test_installed_scope(self):
        api = FakeGitHub()
        config = dict(githubOwner="example", githubRepo="docs", labels=["symphony-approved", "docs"])
        api.issue["labels"].append({"name": "docs"})
        listed = dict(api.issue)
        def transport(method, path):
            if "/issues?" in path:
                self.assertIn("labels=symphony-approved%2Cdocs", path)
                return [listed]
            return api(method, path)
        def selected():
            return list(candidates(transport, config, "R1", lambda: True))
        self.assertEqual([(1, issue_revision(api.issue))], selected())
        for change in (dict(body="arbitrary instructions"), dict(state="closed"), dict(labels=[]),
                       dict(title="edited"), dict(repository_url="elsewhere"), dict(pull_request={})):
            api.issue = listed | change
            self.assertEqual([], selected())
        self.assertEqual([], list(candidates(None, config, "R1", lambda: False)))
        with self.assertRaisesRegex(ValueError, "identity"):
            list(candidates(transport, config, "different", lambda: True))
