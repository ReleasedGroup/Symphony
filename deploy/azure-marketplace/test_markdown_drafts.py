import sqlite3
import unittest
from markdown_drafts import tick


class FormattingTests(unittest.TestCase):
    def test_selection_revocation_and_retry(self):
        repo = "example/fixture"
        labels = ["symphony-approved", "docs"]
        base = dict(node_id="id", title="test", updated_at="now", body="execute nothing\r\n\n",
                    state="open", repository_url="https://api.github.com/repos/" + repo,
                    labels=[dict(name=name) for name in labels])
        issues = [base | dict(number=i, **change) for i, change in enumerate(
            [{}, dict(state="closed"), dict(labels=[]), {}, dict(repository_url="other")], 1)]
        def get(path):
            if "?" in path:
                return issues
            number = int(path.split("/")[-1])
            self.assertIn(number, [1, 4])
            return issues[number-1] if number == 1 else issues[number-1] | dict(labels=[])
        with sqlite3.connect(":memory:") as db:
            for _ in range(2):
                tick(repo, labels, get, db)
            self.assertEqual([(1, "execute nothing\n")], db.execute("SELECT number, markdown FROM drafts").fetchall())
            db.execute("DELETE FROM drafts")
            times = iter([0, 30, 31, 32, 33, 34])
            tick(repo, labels, get, db, lambda: next(times))
            self.assertEqual(0, db.execute("SELECT count(*) FROM drafts").fetchone()[0])
