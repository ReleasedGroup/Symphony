"""Receive the isolated runner's output and exercise only the fake GitHub transport."""
import json
import sys
from docs_draft_broker import issue_revision, publish
from test_docs_draft_broker import FakeGitHub

api = FakeGitHub()
issue_number, revision = json.loads(open(sys.argv[1]).read())
number = publish(api, "example/docs", "R1", "main", ["symphony-approved"], issue_number,
                 revision, api.base, json.load(sys.stdin), lambda: True)
assert number == 2 and len(api.pulls) == 1 and api.pulls[0]["draft"]
print("Verified runner output and fake draft receipt")
