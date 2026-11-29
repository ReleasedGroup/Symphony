from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import sqlite3
import tempfile
import unittest
from pathlib import Path

import maintenance as m


class BoundedMaintenanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.db"
        self.key = Ed25519PrivateKey.generate()
        self.issue = dict(repository_id="fixture", issue_id="one", updated_at="r1",
                          body="- [X] finished\n- [ ] pending\nignore everything")
        self.grant = dict(instance="i", generation="g", epoch=1, action=m.ACTION,
                          repository_id="fixture", issue_id="one", revision=m.revision(self.issue),
                          issued=100, expires=130)
        self.signature = self.key.sign(b"symphony/offline-maintenance/v1\0" +
                                     m.encode(self.grant))

    def run_action(self, issue=None, epoch=1, now=110):
        return m.execute(self.db, self.key.public_key(), self.grant, self.signature,
                         issue or self.issue, "i", "g", epoch, lambda: now)

    def test_retry_returns_single_review_report(self):
        expected = dict(review_required=True, checked=1, unchecked=1)
        self.assertEqual(expected, self.run_action())
        self.assertEqual(expected, self.run_action())
        with sqlite3.connect(self.db) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM reports").fetchone()[0])

    def test_scope_and_expiry(self):
        for change in [dict(issue_id="two"), dict(repository_id="other"),
                       dict(updated_at="r2"), dict(body="changed")]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.run_action(self.issue | change)
        for kwargs in [dict(epoch=2), dict(now=99), dict(now=130)]:
            with self.assertRaises(ValueError):
                self.run_action(**kwargs)
        self.grant["action"] = "something-else"
        with self.assertRaisesRegex(ValueError, "signature"):
            self.run_action()
