import unittest
from unittest.mock import patch
from maintenance import revision
from tracker import GitHubIssues


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = GitHubIssues("demo", "fixture", ["approved"], "synthetic")
        url = "https://api.github.com/repos/demo/fixture"
        self.repo = dict(url=url, node_id="R1")
        self.issue = dict(url=url + "/issues/1", repository_url=url, number=1, title="Review",
                          body="- [ ] pending", updated_at="t1", node_id="I1", state="open",
                          labels=[{"name": "approved"}])

    def test_preview_and_recheck(self):
        with patch.object(self.tracker, "_get", side_effect=[self.repo, self.issue] * 2) as get:
            first = self.tracker.read(1)
            self.assertEqual(first, self.tracker.recheck(1, revision(first)))
            self.assertEqual([call.args[0] for call in get.call_args_list],
                             ["/repos/demo/fixture", "/repos/demo/fixture/issues/1"] * 2)
        for change in [dict(labels=[]), dict(state="closed"), dict(pull_request={}),
                       dict(repository_url="elsewhere"), dict(number=2), dict(body="edited"),
                       dict(updated_at="t2"), dict(node_id="replaced")]:
            with self.subTest(change=change), patch.object(self.tracker, "_get",
                    side_effect=[self.repo, self.issue | change]), self.assertRaises(ValueError):
                self.tracker.recheck(1, revision(first))
