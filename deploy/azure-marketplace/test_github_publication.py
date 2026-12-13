import base64
import json
import socketserver
import threading
import hmac
import time
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import github_publication as publication

REPO = "example/fixture"
REPO_ID = "R_test"
CONFIG = {"githubOwner": "example", "githubRepo": "fixture", "baseBranch": "main"}
BASE = "a" * 40
HEAD = "b" * 40
BRANCH = "symphony/issue-11-" + "f" * 32
MERGE = "c" * 40


class GithubPublicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = publication.db_open(self.root / "actions.sqlite")
        self.addCleanup(self.db.close)

    def propose(self, action, details, key="test-request"):
        return publication.propose(self.db, "11", key, action, details, CONFIG, "generation-one")

    def approved(self, action, details, config=CONFIG):
        status = publication.propose(self.db, "11", "test-request", action, details, config, "generation-one")
        record = status["id"], status["digest"]
        publication.transition(self.db, *record, "pending", "approved", repository_id=REPO_ID)
        publication.transition(self.db, *record, "approved", "requested", workspace="11")
        return publication.transition(self.db, *record, "requested", "applying")

    def test_cleanup_grant_is_bound_to_the_issue_repository_base_key_and_expiry(self):
        with patch.object(publication.time, "time", return_value=1830000000):
            self.assertTrue(publication.verify_cleanup_grant(
                "1830000060.af4a70200f781c0139b3ca0712313791785f907bd0570050682fbfe69705be8d", "11", CONFIG, "fixture-key"))
        expiry = str(int(time.time()) + 180)
        def sign(when):
            payload = "\n".join(("symphony-cleanup-v1", REPO, "main", "11", when)).encode()
            return when + "." + hmac.digest(b"fixture-key", payload, "sha256").hex()
        grant = sign(expiry)
        self.assertTrue(publication.verify_cleanup_grant(grant, "11", CONFIG, "fixture-key"))
        for proof, issue, config, key in ((grant, "12", CONFIG, "fixture-key"),
                (grant, "11", {**CONFIG, "baseBranch": "other"}, "fixture-key"),
                (grant, "11", {**CONFIG, "githubRepo": "other"}, "fixture-key"),
                (grant, "11", CONFIG, "wrong"), (sign("1"), "11", CONFIG, "fixture-key")):
            with self.subTest(issue=issue, config=config), self.assertRaises(ValueError):
                publication.verify_cleanup_grant(proof, issue, config, key)

    def test_closed_issue_cleanup_publishes_and_merges_one_followup(self):
        config = {**CONFIG, "githubPublicationMode": "vm"}
        meta = {"node_id": REPO_ID, "full_name": REPO, "allow_squash_merge": True}
        pr = {"number": 24, "state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
              "head": {"sha": HEAD, "repo": meta}, "base": {"ref": "main", "repo": meta}, "html_url": "fixture/24"}
        writes = []
        def api(method, path, body=None):
            if path == "/repos/" + REPO:
                return meta
            if path.endswith("/issues/11"):
                return {"number": 11, "state": "closed"}
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": BASE}}
            if path.endswith("/git/commits/" + BASE):
                return {"tree": {"sha": "tree"}}
            if path.endswith("/git/trees/tree"):
                return {"tree": [{"path": "obsolete.txt", "mode": "100644", "type": "blob"}]}
            if method == "POST" and path.endswith("/git/trees"):
                self.assertEqual(body["tree"], [{"path": "obsolete.txt", "mode": "100644", "type": "blob", "sha": None},
                                               {"path": "image.bin", "mode": "100644", "type": "blob", "sha": "binary-blob"}])
                return {"sha": "next-tree"}
            if method == "POST" and path.endswith("/git/blobs"):
                self.assertEqual(body, {"encoding": "base64", "content": "/wA="})
                return {"sha": "binary-blob"}
            if method == "POST" and path.endswith("/git/commits"):
                return {"sha": HEAD}
            if method == "POST" and path.endswith("/git/refs"):
                pr["head"]["ref"] = body["ref"].removeprefix("refs/heads/")
                return {"object": {"sha": HEAD}}
            if "/git/ref/heads/symphony/" in path:
                return {"object": {"sha": HEAD}}
            if method == "POST" and path.endswith("/pulls"):
                self.assertIs(body["draft"], False)
                writes.append("publish")
                return pr
            if path.endswith("/pulls/24"):
                return pr
            if path == "/graphql":
                return {"data": {"node": {"pullRequest": {"headRefOid": HEAD, "baseRef": {"target": {"oid": BASE}},
                    "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                    "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {"state": "SUCCESS"}}}]}}}}}
            if path == f"/repos/{REPO}/compare/{BASE}...{HEAD}?per_page=1":
                return {"files": [{"filename": "obsolete.txt", "status": "removed"}, {"filename": "image.bin", "status": "added"}]}
            if method == "PUT" and path.endswith("/pulls/24/merge"):
                writes.append("merge")
                return {"merged": True, "sha": MERGE}
            self.fail(f"Unexpected {method} {path}")

        def submit(key, action, details, cleanup):
            return publication.submit(self.db, "11", {"requestKey": key, "operation": action, "details": details},
                                      config, "generation", "writer", lambda _: api, cleanup=cleanup)

        changes = {"baseSha": BASE, "message": "Remove obsolete file", "title": "Follow-up for #11",
                   "body": "Recover the remaining changes.", "files": [{"path": "obsolete.txt", "text": None}, {"path": "image.bin", "base64": "/wA="}]}
        with self.assertRaisesRegex(ValueError, "no longer open"):
            submit("ordinary-worker", "publish_pull_request", changes, False)
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            submit("cleanup-comments", "comment_issue", {"body": "fixture"}, True)
        created = submit("cleanup-publish", "publish_pull_request", changes, True)
        self.assertEqual(created["receipt"]["number"], 24)
        self.assertEqual(submit("cleanup-retry", "publish_pull_request", changes, True)["existingPullRequest"], 24)
        merged = submit("cleanup-merge", "merge_pull_request", {"number": 24, "baseSha": BASE, "headSha": HEAD}, True)
        self.assertEqual(merged["receipt"]["mergeSha"], MERGE)
        self.assertEqual(writes, ["publish", "merge"])

    def test_worker_submission_executes_once_and_pins_the_repository(self):
        config = {**CONFIG, "githubPublicationMode": "vm"}
        args = {"requestKey": "auto-create", "operation": "create_issue",
                "details": {"title": "Fixture", "body": "Details"}}
        identity = {"node_id": REPO_ID, "full_name": REPO}
        writes = []

        def submit():
            return publication.submit(self.db, "11", args, config, "generation", "setup-token", lambda _: api)

        def api(method, path, body=None):
            if path == "/repos/" + REPO:
                return identity
            if method == "GET":
                return {"state": "open", "number": 11}
            writes.append(body)
            self.assertEqual(submit()["state"], "applying")
            return {"number": 12, "html_url": "https://github.com/example/fixture/issues/12"}

        result = submit()
        self.assertEqual(result["state"], "applied")
        self.assertEqual(result["receipt"]["number"], 12)
        self.assertEqual(submit(), result)
        args["requestKey"] = "auto-next"
        identity["node_id"] = "R_replaced"
        with self.assertRaisesRegex(ValueError, "identity changed"):
            submit()
        self.assertEqual(len(writes), 1)
        identity["node_id"] = REPO_ID
        self.assertEqual(submit()["state"], "applied")
        self.assertEqual(len(writes), 2)

    def test_external_submission_and_unknown_write_outcome_do_not_replay(self):
        args = {"requestKey": "comment-issue", "operation": "comment_issue", "details": {"body": "Fixture"}}
        external = {**CONFIG, "githubPublicationMode": "external"}
        factory = Mock()
        status = publication.submit(self.db, "11", args, external, "manual", "", factory)
        self.assertEqual(status["state"], "pending")
        factory.assert_not_called()
        args["requestKey"] = "auto-comment"
        auto = {**CONFIG, "githubPublicationMode": "vm"}
        writes = []

        def api(method, path, body=None):
            if path == "/repos/" + REPO:
                return {"node_id": REPO_ID, "full_name": REPO}
            if method == "GET":
                return {"state": "open", "number": 11}
            writes.append(body)
            raise TimeoutError("Connection lost after sending the comment.")

        def submit():
            return publication.submit(self.db, "11", args, auto, "automatic", "setup-token", lambda _: api)

        with self.assertRaises(TimeoutError):
            submit()
        self.assertEqual(submit()["state"], "applying")
        self.assertEqual(len(writes), 1)

    def test_worker_converts_its_open_pr_and_recovers_a_lost_graphql_response(self):
        meta = {"node_id": REPO_ID, "full_name": REPO}
        pr = {"node_id": "PR_fixture", "number": 24, "state": "open", "draft": False, "updated_at": "reviewed",
              "head": {"sha": HEAD, "ref": BRANCH, "repo": meta}, "base": {"ref": "main", "repo": meta}, "html_url": "fixture/24"}
        calls = []
        def api(method, path, body=None):
            if path == "/graphql":
                self.assertEqual(method, "POST")
                self.assertEqual(body["variables"], {"id": "PR_fixture"})
                self.assertIn("convertPullRequestToDraft", body["query"])
                calls.append(path)
                pr.update(draft=True, updated_at="after-conversion")
                raise OSError("lost response")
            if path.endswith("/pulls/24"):
                return pr
            if path.endswith("/issues/11"):
                return {"state": "open", "number": 11}
            self.assertEqual(path, "/repos/" + REPO)
            return meta
        args = {"requestKey": "requested-draft", "operation": "convert_pull_request_to_draft",
                "details": {"number": 24, "headSha": HEAD, "expectedUpdatedAt": "reviewed"}}
        def submit():
            return publication.submit(self.db, "11", args, {**CONFIG, "githubPublicationMode": "vm"}, "gen", "writer", lambda _: api)
        with self.assertRaisesRegex(OSError, "lost response"):
            submit()
        result = submit()
        self.assertEqual(result["state"], "applied")
        self.assertIs(result["receipt"]["draft"], True)
        self.assertEqual(result["receipt"]["headSha"], HEAD)
        pr.update(draft=False, updated_at="maintainer-marked-ready")
        self.assertEqual(submit(), result)
        args["requestKey"] = "stale-conversion"
        with self.assertRaisesRegex(publication.TargetChanged, "changed after review"):
            submit()
        pr["head"]["ref"] = "symphony/issue-99-" + "f" * 32
        with self.assertRaisesRegex(publication.TargetChanged, "scope or reviewed head"):
            submit()
        self.assertEqual(calls, ["/graphql"])

    def test_draft_conversion_requires_github_to_confirm_the_reviewed_revision(self):
        claimed = self.approved("convert_pull_request_to_draft", {"number": 9, "headSha": HEAD, "expectedUpdatedAt": "observed"})
        meta = {"node_id": REPO_ID, "full_name": REPO}
        pr = {"number": 9, "state": "open", "draft": False, "node_id": "PR_fixture", "updated_at": "observed",
              "head": {"sha": HEAD, "ref": BRANCH, "repo": meta}, "base": {"ref": "main", "repo": meta}, "html_url": "fixture/9"}
        proof = {"id": pr["node_id"], "number": 9, "state": "OPEN", "isDraft": True, "headRefOid": HEAD}
        def api(method, path, body=None):
            if path.endswith("/pulls/9"):
                return pr
            if path == "/graphql":
                return {"data": {"convertPullRequestToDraft": {"pullRequest": proof}}}
            return meta
        def convert():
            return publication.execute(api, claimed["manifest"], claimed["digest"], REPO, REPO_ID, "main")
        self.assertIs(convert()["draft"], True)
        proof["headRefOid"] = BASE
        with self.assertRaisesRegex(ValueError, "did not confirm draft conversion"):
            convert()

    def test_draft_option_requires_a_boolean_on_create_only(self):
        fields = {"title": "Draft", "body": "For review", "message": "Docs", "baseSha": BASE,
                  "files": [{"path": "docs.md", "text": "Review me"}]}
        for option in ("true", 1, None):
            with self.subTest(option=option), self.assertRaisesRegex(ValueError, "boolean"):
                publication.validate("publish_pull_request", {**fields, "draft": option})
        with self.assertRaises(ValueError):
            publication.validate("update_pull_request", {"number": 24, "headSha": HEAD, "message": "Docs", "files": fields["files"], "draft": True})

    def test_operator_approval_is_exact_atomic_and_issue_scoped(self):
        info = {"title": "Test issue", "body": "Evidence"}
        request = self.propose("create_issue", info)
        self.assertEqual(request, self.propose("create_issue", info))
        with self.assertRaises(ValueError):
            self.propose("create_issue", {**info, "body": "Changed"})
        with self.assertRaises(ValueError):
            publication.lookup(self.db, request["id"], workspace="12")
        for state, digest in (("approved", request["digest"]), ("pending", "0" * 64)):
            with self.assertRaises(ValueError):
                publication.transition(self.db, request["id"], digest, state, "requested")
        claimed = self.approved("create_issue", info)
        self.assertEqual(claimed["repositoryId"], REPO_ID)
        with self.assertRaises(ValueError):
            publication.transition(self.db, request["id"], request["digest"], "requested", "applying")
        self.assertEqual(claimed["manifest"]["details"], info)
        with self.assertRaises(ValueError):
            publication.complete(self.db, request["id"], request["digest"], request)

    def test_expiration_and_protected_paths(self):
        request = self.propose("create_branch", {"baseSha": BASE})
        with patch.object(publication.time, "time", return_value=2**40), self.assertRaises(ValueError):
            publication.transition(self.db, request["id"], request["digest"], "pending", "approved")
        for path in (
            ".git/config",
            "src/../x",
            ".github/workflows/job.yml",
            "/outside",
            "a/.codex/config.toml",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                publication.validate(
                    "update_pull_request",
                    {
                        "number": 9,
                        "message": "update",
                        "headSha": HEAD,
                        "files": [{"path": path, "text": "test"}],
                    },
                )
        with self.assertRaises(ValueError):
            publication.validate(
                "merge_pull_request", {"number": 9, "headSha": HEAD, "baseSha": BASE, "force": True}
            )

    def test_catalog_owns_trust_and_revocation_blocks_pending_file_changes(self):
        path = ".github/workflows/cd-release.yml"
        config = {**CONFIG, "trustedWorkflowPaths": [path]}
        (self.root / "config").write_text(json.dumps(config))
        def policy():
            return publication.reconciliation.publication_config(self.root)
        self.assertEqual(policy()["trustedWorkflowPaths"], [])
        (self.root / "catalog").write_text(json.dumps({"trustedWorkflowPaths": [path]}))
        files = [{"path": path, "text": "name: Release"}, {"path": "README.md", "text": "Release notes"}]
        cases = [
            ("publish_pull_request", {"baseSha": BASE, "message": "release", "title": "Release", "body": "Changes", "files": files}),
            ("update_pull_request", {"number": 9, "headSha": HEAD, "message": "release", "files": files}),
            ("reconcile_pull_request", {"number": 9, "baseSha": BASE, "headSha": HEAD, "resolutions": [{"path": path, "take": "head"}]}),
        ]
        for other in (".github/workflows/deploy.yml", ".GITHUB/WORKFLOWS/cd-release.yml", ".git/config", ".codex/config.toml"):
            with self.subTest(path=other), self.assertRaises(ValueError):
                publication.validate("update_pull_request", {**cases[1][1], "files": [{"path": other, "text": None}]}, {path})
        requests = [publication.propose(self.db, "11", action, action, details, policy(), "generation-one")
                    for action, details in cases]
        (self.root / "catalog").write_text("{}")
        api = Mock()
        for req in requests:
            with self.assertRaisesRegex(ValueError, "protected"):
                publication.execute_approved(self.db, req["id"], req["digest"], "11", policy(), "test-writer",
                                             lambda _: api, automatic=True)
            self.assertEqual(publication.lookup(self.db, req["id"])["state"], "pending")
        api.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM repository_bindings").fetchone()[0], 0)

    def test_external_publisher_can_retry_denied_workflow_after_an_explicit_grant(self):
        path = ".github/workflows/release.yaml"
        config = {**CONFIG, "trustedWorkflowPaths": [path]}
        claimed = self.approved("update_pull_request", {"number": 9, "headSha": HEAD, "message": "release",
                                                        "files": [{"path": path, "text": "name: Release"}]}, config)
        journal = self.root / "writer.sqlite"
        args = claimed, claimed["digest"], REPO, REPO_ID, "main", Mock(), journal
        with patch.object(publication, "execute", return_value={"number": 9, "headSha": MERGE}) as execute:
            with self.assertRaisesRegex(ValueError, "protected"):
                publication.publish_once(*args)
            execute.assert_not_called()
            receipt = publication.publish_once(*args, trusted={path})
            self.assertEqual(publication.publish_once(*args), receipt)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.kwargs["trusted"], {path})

    def test_classic_workflow_scope_is_checked_before_any_remote_mutation(self):
        path = ".github/workflows/release.yml"
        claimed = self.approved("update_pull_request", {"number": 9, "headSha": HEAD, "message": "release",
                                "files": [{"path": path, "text": "name: Release"}]}, {**CONFIG, "trustedWorkflowPaths": [path]})
        api = Mock(token="ghp_fixture", return_value={"full_name": REPO, "node_id": REPO_ID})
        response = Mock(headers={"X-OAuth-Scopes": "repo, read:org"})
        with patch.object(publication, "GitHub") as client:
            client.return_value.opener.open.return_value = nullcontext(response)
            args = claimed, claimed["digest"], REPO, REPO_ID, "main", api, self.root / "journal.sqlite"
            with self.assertRaisesRegex(publication.MissingWorkflowScope, "Enable workflow"):
                publication.publish_once(*args, trusted={path})
            api.assert_called_once_with("GET", "/repos/" + REPO)
            request = client.return_value.opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.github.com/repos/" + REPO)
            response.headers["X-OAuth-Scopes"] = "repo, workflow"
            publication.require_workflow_scope(REPO, api.token)
            client.reset_mock()
            publication.require_workflow_scope(REPO, "github_pat_fixture")
            publication.require_workflow_scope(REPO, "ghs_fixture")
            client.assert_not_called()

    def test_external_merge_denial_can_retry_without_repeating_a_write(self):
        path = ".github/workflows/release.yml"
        claimed = self.approved("merge_pull_request", {"number": 9, "headSha": HEAD, "baseSha": BASE})
        meta = {"node_id": REPO_ID, "full_name": REPO, "allow_squash_merge": True}
        pr = {"html_url": "https://github.com/example/fixture/pull/9", "state": "open", "draft": False,
              "mergeable": True, "mergeable_state": "clean",
              "base": {"ref": "main", "repo": meta}, "head": {"ref": BRANCH, "repo": meta, "sha": HEAD}}
        writes = []
        def api(method, url, body=None):
            if method == "PUT":
                writes.append(body)
                return {"merged": True, "sha": MERGE}
            if url == "/graphql":
                return {"data": {"node": {"pullRequest": {"headRefOid": HEAD, "baseRef": {"target": {"oid": BASE}},
                    "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                    "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {"state": "SUCCESS"}}}]}}}}}
            root = "/repos/" + REPO
            return {root: meta, root + "/pulls/9": pr, root + "/git/ref/heads/main": {"object": {"sha": BASE}},
                    root + f"/compare/{BASE}...{HEAD}?per_page=1": {"files": [{"filename": path}]}}[url]
        args = claimed, claimed["digest"], REPO, REPO_ID, "main", api, self.root / "journal.sqlite"
        with self.assertRaisesRegex(ValueError, "protected"):
            publication.publish_once(*args)
        self.assertEqual(writes, [])
        result = publication.publish_once(*args, trusted={path})
        self.assertEqual(result["mergeSha"], MERGE)
        self.assertEqual(publication.publish_once(*args), result)
        self.assertEqual(writes, [{"sha": HEAD, "merge_method": "squash"}])

    def test_merge_checks_both_workflow_names_at_immutable_revisions(self):
        old, new = ".github/workflows/release.yml", ".github/workflows/nightly.yaml"
        pr = {"head": {"ref": BRANCH}, "changed_files": 1}
        details = {"headSha": HEAD, "baseSha": BASE}
        api = Mock(return_value={"files": [{"filename": new, "previous_filename": old, "status": "renamed"}]})
        for grant in (set(), {old}, {new}):
            with self.subTest(grant=grant), self.assertRaisesRegex(ValueError, "protected"):
                publication.verify_merge_workflows(api, REPO, "main", pr, details, "writer", grant)
        publication.verify_merge_workflows(api, REPO, "main", pr, details, "writer", {old, new})
        api.assert_called_with("GET", f"/repos/{REPO}/compare/{BASE}...{HEAD}?per_page=1")

    def test_large_or_unavailable_comparison_uses_a_pinned_git_diff(self):
        workflow = ".github/workflows/hidden.yml"
        pr = {"head": {"ref": BRANCH}, "changed_files": 301}
        details = {"headSha": HEAD, "baseSha": BASE}
        plan = Mock()
        plan.git.return_value.stdout = workflow.encode() + b"\0"
        for api in (Mock(return_value={"files": [{"filename": "README"}] * 300}),
                    Mock(return_value={"files": []}), Mock(side_effect=ValueError("GitHub response too large"))):
            with patch.object(publication.reconciliation, "open_plan", return_value=nullcontext(plan)) as opened:
                with self.assertRaisesRegex(ValueError, "protected"):
                    publication.verify_merge_workflows(api, REPO, "main", pr, details, "writer", set())
                opened.assert_called_once_with(REPO, BRANCH, "main", HEAD, BASE, "writer", inspect_merge=False)
                publication.verify_merge_workflows(api, REPO, "main", pr, details, "writer", {workflow})
        self.assertIn(f"{BASE}...{HEAD}", plan.git.call_args.args)
        self.assertIn("--no-renames", plan.git.call_args.args)

    def test_native_writer_retries_share_one_claim_and_receipt(self):
        request = self.propose("create_issue", {"title": "Fixture", "body": "Details"})
        args = self.db, request["id"], request["digest"], "11", CONFIG, "fixture-token"

        def api(method, path, body=None):
            if method == "GET":
                return {"node_id": REPO_ID, "full_name": REPO}
            retry = publication.execute_approved(*args, api_factory=factory)
            self.assertEqual(retry["state"], "applying")
            return {"number": 15, "html_url": "https://github.com/example/fixture/issues/15"}

        factory = Mock(return_value=api)
        with self.assertRaises(ValueError):
            publication.execute_approved(*args, api_factory=factory)
        factory.assert_not_called()
        publication.transition(
            self.db, request["id"], request["digest"], "pending", "approved", repository_id=REPO_ID
        )
        result = publication.execute_approved(*args, api_factory=factory)
        self.assertEqual(result["receipt"]["number"], 15)
        self.assertEqual(publication.execute_approved(*args, api_factory=factory), result)
        factory.assert_called_once_with("fixture-token")

    def test_external_receipt_recovery_never_repeats_a_mutation(self):
        claimed = self.approved("create_issue", {"title": "Fixture", "body": "Details"})
        api = Mock(
            side_effect=[
                {"node_id": REPO_ID, "full_name": REPO},
                {
                    "number": 12,
                    "html_url": "https://github.com/example/fixture/issues/12",
                    "updated_at": "now",
                },
            ]
        )

        def send():
            return publication.publish_once(
                claimed, claimed["digest"], REPO, REPO_ID, "main", api, self.root / "journal.sqlite"
            )

        result = send()
        self.assertEqual(send(), result)
        self.assertEqual(api.call_count, 2)
        arg = self.db, claimed["id"], claimed["digest"], result
        self.assertEqual(publication.complete(*arg), publication.complete(*arg))
        self.assertEqual(result["number"], 12)

    def test_ambiguous_failure_requires_reconciliation(self):
        claimed = self.approved("comment_issue", {"body": "Working on this"})
        api = Mock(side_effect=OSError("connection interrupted"))
        args = claimed, claimed["digest"], REPO, REPO_ID, "main", api, self.root / "external.sqlite"
        with self.assertRaises(OSError):
            publication.publish_once(*args)
        with self.assertRaisesRegex(ValueError, "already attempted"):
            publication.publish_once(*args)
        self.assertEqual(api.call_count, 1)

    def test_merge_requires_the_approved_repository_branch_head_base_and_github_status(self):
        claimed = self.approved("merge_pull_request", {"headSha": HEAD, "baseSha": BASE, "number": 9})
        manifest = claimed["manifest"]
        meta = {"full_name": REPO, "node_id": REPO_ID, "allow_squash_merge": True}
        pr = {
            "number": 9,
            "state": "open",
            "base": {"ref": "main", "repo": meta},
            "head": {"ref": BRANCH, "repo": meta, "sha": HEAD},
            "mergeable": True,
            "mergeable_state": "clean",
            "draft": False,
            "html_url": "https://github.com/example/fixture/pull/9",
        }

        def apply(candidate, base=BASE, repo_id=REPO_ID):
            api = Mock(
                side_effect=[meta, candidate, {"object": {"sha": base}}, {"files": [{"filename": "src/app.cs"}]}, {"merged": True, "sha": MERGE}]
            )
            self.last_api = api
            return publication.execute(api, manifest, claimed["digest"], REPO, repo_id, "main")

        for candidate, base, identity in (
            (pr, HEAD, REPO_ID),
            (pr, BASE, "R_other"),
            ({**pr, "draft": True}, BASE, REPO_ID),
            ({**pr, "mergeable_state": "blocked"}, BASE, REPO_ID),
            ({**pr, "head": {**pr["head"], "sha": BASE}}, BASE, REPO_ID),
            ({**pr, "head": {**pr["head"], "ref": "another-branch"}}, BASE, REPO_ID),
        ):
            with (
                self.subTest(candidate=candidate, base=base, identity=identity),
                self.assertRaises(ValueError),
            ):
                apply(candidate, base, identity)
            self.assertTrue(all(call.args[0] == "GET" for call in self.last_api.call_args_list))
        result = apply(pr)
        self.assertEqual(result["mergeSha"], MERGE)
        self.last_api.assert_called_with(
            "PUT", "/repos/example/fixture/pulls/9/merge", {"sha": HEAD, "merge_method": "squash"}
        )

    def test_new_worker_resumes_only_its_deferred_merge_at_the_submitted_revisions(self):
        config = {**CONFIG, "githubPublicationMode": "vm"}
        root = "/repos/" + REPO
        pr = {"state": "open", "draft": False, "mergeable": True, "mergeable_state": "unstable",
              "base": {"ref": "main", "repo": {"node_id": REPO_ID}},
              "head": {"ref": BRANCH, "sha": HEAD, "repo": {"node_id": REPO_ID}}, "html_url": "https://example.test/9"}
        writes = []
        check_state = "PENDING"
        query_errors = [{"message": "Variable $threads of type Boolean! was provided invalid value"}]

        def api(method, path, body=None):
            if method == "PUT":
                writes.append((path, body))
                return {"merged": True, "sha": MERGE}
            if path == "/graphql":
                self.assertEqual(body["query"], publication.MERGE_CHECKS)
                self.assertEqual(body["variables"], {"repository": REPO_ID, "number": 9, "threads": False})
                self.assertIs(body["variables"]["threads"], False)
                if query_errors:
                    return {"errors": query_errors}
                return {"data": {"node": {"pullRequest": {"headRefOid": pr["head"]["sha"], "baseRef": {"target": {"oid": BASE}},
                        "mergeStateStatus": "CLEAN", "reviewDecision": None, "commits": {"nodes": [{"commit": {
                            "oid": pr["head"]["sha"], "statusCheckRollup": {"state": check_state}}}]}}}}}
            return {root: {"node_id": REPO_ID, "full_name": REPO, "allow_squash_merge": True},
                    root + "/issues/11": {"number": 11, "state": "open"}, root + "/pulls/9": pr,
                    root + f"/compare/{BASE}...{pr['head']['sha']}?per_page=1": {"files": [{"filename": "src/app.cs"}]},
                    root + "/git/ref/heads/main": {"object": {"sha": BASE}}}[path]

        def resume(workspace="11", generation="generation-one", policy=config):
            return publication.resume_work(self.db, workspace, policy, generation, "writer", lambda _: api)

        request = {"requestKey": "merge-first", "operation": "merge_pull_request",
                   "details": {"number": 9, "headSha": HEAD, "baseSha": BASE}}
        result = publication.submit(self.db, "11", request, config, "generation-one", "writer", lambda _: api)
        self.assertEqual((result["state"], result["mergeState"]), ("waiting_for_checks", "checks_unavailable"))
        self.assertFalse(writes)
        query_errors = []
        retry = resume()["merge"]
        self.assertEqual((retry["id"], retry["mergeState"]), (result["id"], "PENDING"))
        self.assertNotIn("merge", resume("12"))
        self.assertNotIn("merge", resume(generation="different"))
        self.assertNotIn("merge", resume(policy={**config, "githubPublicationMode": "external"}))
        self.assertEqual(writes, [])
        pr["head"]["sha"] = "d" * 40
        self.assertEqual(resume()["merge"]["state"], "stale")
        self.assertEqual(writes, [])
        request["requestKey"] = "merge-new-head"
        request["details"]["headSha"] = pr["head"]["sha"]
        publication.submit(self.db, "11", request, config, "generation-one", "writer", lambda _: api)
        pr["mergeable_state"] = "clean"
        pr["mergeable"] = None
        check_state = "FAILURE"
        blocker = resume()["merge"]
        self.assertEqual((blocker["state"], blocker["nextTool"]), ("checks_failed", "github_check_logs"))
        self.assertEqual(writes, [])
        check_state = "SUCCESS"
        self.assertEqual(resume()["merge"]["state"], "waiting_for_checks")
        self.assertEqual(writes, [])
        pr["mergeable"] = True
        self.assertEqual(resume()["merge"]["receipt"]["mergeSha"], MERGE)
        self.assertNotIn("merge", resume())
        self.assertEqual(writes, [(root + "/pulls/9/merge", {"sha": "d" * 40, "merge_method": "squash"})])

    def test_conflicts_behind_and_drafts_have_distinct_durable_recovery_and_comment_keys(self):
        config = {**CONFIG, "githubPublicationMode": "vm"}
        root = "/repos/" + REPO
        meta = {"node_id": REPO_ID, "full_name": REPO}
        pr = {"state": "open", "draft": False, "mergeable": False, "mergeable_state": "dirty",
              "head": {"sha": HEAD, "ref": BRANCH, "repo": meta}, "base": {"ref": "main", "repo": meta}}
        base = BASE
        comments = []
        def api(method, path, body=None):
            if method == "POST" and path == root + "/issues/9/comments":
                comments.append(body)
                return {"html_url": "https://example.test/9#comment"}
            if method == "POST" and path == "/graphql":
                return {"data": {"node": {"pullRequest": {"headRefOid": HEAD, "baseRef": {"target": {"oid": base}},
                        "mergeStateStatus": "UNKNOWN", "commits": {"nodes": [{"commit": {"oid": HEAD,
                        "statusCheckRollup": {"state": "PENDING"}}}]}}}}}
            self.assertEqual(method, "GET")
            return {root: meta, root + "/issues/11": {"number": 11, "state": "open"},
                    root + "/pulls/9": pr, root + "/git/ref/heads/main": {"object": {"sha": base}}}[path]
        def submit(key, operation, details):
            return publication.submit(self.db, "11", {"requestKey": key, "operation": operation, "details": details},
                                      config, "generation-one", "writer", lambda _: api)
        def resume():
            return publication.resume_work(self.db, "11", config, "generation-one", "writer", lambda _: api)["merge"]
        first = submit("first-merge", "merge_pull_request", {"number": 9, "headSha": HEAD, "baseSha": BASE})
        self.assertEqual((first["state"], first["nextTool"]), ("conflicts", "github_merge_conflicts"))
        self.assertEqual(resume(), first)
        key = first["statusRequestKey"]
        comment = {"number": 9, "body": "A file requires resolution.", "headSha": HEAD}
        self.assertEqual(submit(key, "comment_pull_request", comment), submit(resume()["statusRequestKey"], "comment_pull_request", comment))
        self.assertEqual(len(comments), 1)
        self.assertEqual(resume()["statusCommentState"], "applied")
        pr.update(draft=True)
        draft = resume()
        self.assertEqual((draft["state"], draft["nextTool"]), ("draft", "github_pull_request"))
        self.assertNotEqual(draft["statusRequestKey"], key)
        pr.update(draft=False, mergeable=True, mergeable_state="behind")
        self.assertEqual(resume()["state"], "behind")
        pr.update(mergeable=None, mergeable_state="unknown")
        self.assertEqual(resume()["state"], "waiting_for_checks")
        base = MERGE
        self.assertEqual(resume()["state"], "stale")

    def test_check_gate_uses_the_live_base_branch_and_the_exact_head_rollup(self):
        details = {"number": 9, "headSha": HEAD, "baseSha": BASE}
        pr = {"headRefOid": HEAD, "baseRefOid": MERGE, "baseRef": {"target": {"oid": BASE}}, "mergeStateStatus": "CLEAN",
              "reviewDecision": None, "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": None}}]}}
        api = Mock(return_value={"data": {"node": {"pullRequest": pr}}})
        publication.verify_merge_checks(api, REPO_ID, details)
        pr["baseRef"]["target"]["oid"] = MERGE
        with self.assertRaises(publication.TargetChanged):
            publication.verify_merge_checks(api, REPO_ID, details)
        pr["baseRef"] = None
        with self.assertRaises(publication.MergeWaiting):
            publication.verify_merge_checks(api, REPO_ID, details)
        pr.update(baseRef={"target": {"oid": BASE}}, mergeable="CONFLICTING")
        with self.assertRaises(publication.MergeBlocked):
            publication.verify_merge_checks(api, REPO_ID, details)

    def test_uncertain_reconciliation_recovers_its_journaled_head_without_republishing(self):
        root = "/repos/" + REPO
        config = {**CONFIG, "githubPublicationMode": "vm"}
        meta = {"full_name": REPO, "node_id": REPO_ID}
        pr = {"state": "open", "draft": False, "mergeable": False, "mergeable_state": "dirty", "html_url": "https://example.test/9",
              "head": {"repo": meta, "sha": HEAD, "ref": BRANCH}, "base": {"repo": meta, "ref": "main"}}
        def api(method, path, body=None):
            self.assertEqual(method, "GET")
            return {root: meta, root + "/issues/11": {"number": 11, "state": "open"}, root + "/pulls/9": pr,
                    root + "/git/ref/heads/main": {"object": {"sha": BASE}}}[path]
        def submit(key, operation, details):
            return publication.submit(self.db, "11", {"requestKey": key, "operation": operation, "details": details},
                                      config, "generation-one", "writer", lambda _: api)
        details = {"headSha": HEAD, "baseSha": BASE, "number": 9}
        old = submit("merge-before-repair", "merge_pull_request", details)
        plan = Mock()
        plan.resolve.return_value = MERGE
        def lost_reply(branch, sha):
            self.assertEqual((branch, sha), (BRANCH, MERGE))
            row = self.db.execute("SELECT * FROM proposals WHERE request_key='repair-head'").fetchone()
            self.assertEqual(json.loads(row["receipt"])["headSha"], sha)
            self.assertNotIn("receipt", publication.view(row))
            pr["head"]["sha"] = sha
            raise OSError("simulated disconnect after push")
        plan.push.side_effect = lost_reply
        with patch.object(publication.reconciliation, "open_plan", return_value=nullcontext(plan)) as opened:
            rows = {**details, "resolutions": [{"path": "fixture.txt", "text": "both changes"}]}
            with self.assertRaises(OSError):
                submit("repair-head", "reconcile_pull_request", rows)
            resumed = publication.resume_work(self.db, "11", config, "generation-one", "writer", lambda _: api)
            self.assertNotIn("merge", resumed)
            repaired = resumed["reconciliation"]
            self.assertEqual(repaired, submit("repair-head", "reconcile_pull_request", rows))
            self.assertEqual((repaired["state"], repaired["receipt"]["headSha"]), ("applied", MERGE))
            self.assertEqual(publication.lookup(self.db, old["id"])["state"], "stale")
            opened.assert_called_once_with(REPO, BRANCH, "main", HEAD, BASE, "writer", trusted=frozenset())
            plan.push.assert_called_once()

    def test_competing_publish_keys_cannot_create_another_open_issue_pr(self):
        changes = {"title": "Work", "body": "Closes #11", "message": "Work", "baseSha": BASE,
                   "files": [{"path": "src/work.txt", "text": "result"}]}
        claimed = self.approved("publish_pull_request", changes)
        request = self.propose("publish_pull_request", changes, "another-attempt")
        args = self.db, request["id"], request["digest"], "11", {**CONFIG, "githubPublicationMode": "vm"}, "writer"
        api = Mock(return_value={"node_id": REPO_ID, "full_name": REPO})
        with self.assertRaisesRegex(ValueError, "in progress"):
            publication.execute_approved(*args, api_factory=lambda _: api, automatic=True)
        receipt = {"id": claimed["id"], "digest": claimed["digest"], "repository": REPO,
                   "action": "publish_pull_request", "number": 24}
        publication.complete(self.db, claimed["id"], claimed["digest"], receipt)
        api.side_effect = [{"number": 11, "state": "open"}, {"number": 24, "state": "open",
                           "base": {"repo": {"node_id": REPO_ID}}, "head": {"repo": {"node_id": REPO_ID},
                           "ref": "symphony/issue-11-" + claimed["id"]}}]
        result = publication.execute_approved(*args, api_factory=lambda _: api, automatic=True)
        self.assertEqual(result["state"], "existing_pull_request")
        self.assertEqual(result["existingPullRequest"], 24)
        self.assertEqual(publication.execute_approved(*args, api_factory=lambda _: api, automatic=True), result)
        self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))
        self.assertEqual(publication.resume_work(self.db, "11", CONFIG, "generation-one", "")["publishedPullRequests"], [24])

    def test_recovery_does_not_replay_expired_manual_uncertain_or_competing_targets(self):
        policy = {**CONFIG, "githubPublicationMode": "vm"}
        factory = Mock(side_effect=AssertionError("Unexpected GitHub request"))
        def resume():
            return publication.resume_work(self.db, "11", policy, "generation-one", "writer", factory)
        for number, state in [(1,"pending"), (2,"approved"), (3,"applying"), (4,"waiting_for_checks"), (5,"waiting_for_checks")]:
            request = self.propose("merge_pull_request", {"number": number, "headSha": HEAD, "baseSha": BASE}, f"request-{number}")
            with self.db:
                self.db.execute("UPDATE proposals SET state=? WHERE id=?", (state, request["id"]))
        self.assertEqual(resume()["merge"], {"state": "different_targets", "numbers": [4, 5]})
        with patch.object(publication.time, "time", return_value=2**40):
            self.assertNotIn("merge", resume())
        factory.assert_not_called()

    def test_resume_on_one_pr_discards_older_revisions_without_losing_the_current_blocker(self):
        config = {**CONFIG, "githubPublicationMode": "vm"}
        root = "/repos/" + REPO
        meta = {"node_id": REPO_ID, "full_name": REPO}
        pr = {"state": "open", "draft": True, "head": {"repo": meta, "sha": HEAD, "ref": BRANCH},
              "base": {"repo": meta, "ref": "main"}}
        requests = []
        for key, head in (("older-revisions", MERGE), ("current-revisions", HEAD)):
            proposal = self.propose("merge_pull_request", {"number": 9, "headSha": head, "baseSha": BASE}, key)
            with self.db:
                self.db.execute("UPDATE proposals SET state='waiting_for_checks' WHERE id=?", (proposal["id"],))
            requests.append(proposal)
        def api(method, path, body=None):
            self.assertEqual(method, "GET")
            return {root: meta, root + "/pulls/9": pr, root + "/git/ref/heads/main": {"object": {"sha": BASE}},
                    root + "/issues/11": {"number": 11, "state": "open"}}[path]
        result = publication.resume_work(self.db, "11", config, "generation-one", "writer", lambda _: api)
        self.assertEqual((result["merge"]["id"], result["merge"]["state"]), (requests[1]["id"], "draft"))
        self.assertEqual(publication.lookup(self.db, requests[0]["id"])["state"], "stale")

    def test_worktree_publication_snapshots_replay_and_external_claim(self):
        data = b"reviewed lockfile\n" * 80000
        sha = publication.revision(data)
        details = {"number": 9, "message": "Refresh dependencies", "headSha": HEAD,
                   "files": [{"path": "composer.lock", "worktreeSha256": sha}, {"path": "notes.md", "text": "Updated"}]}
        read = Mock(return_value=data)
        args = self.db, "11", "worktree-lock", "update_pull_request", details, CONFIG, "generation-one"
        proposal = publication.propose(*args, blob_reader=read)
        read.assert_called_once_with("11", "composer.lock", sha)
        self.assertNotIn("worktreeBlobs", proposal)
        self.assertEqual(publication.propose(*args, blob_reader=Mock(side_effect=AssertionError)), proposal)
        record = proposal["id"], proposal["digest"]
        publication.transition(self.db, *record, "pending", "approved", repository_id=REPO_ID)
        publication.transition(self.db, *record, "approved", "requested")
        claim = publication.export_proposal(self.db, publication.transition(self.db, *record, "requested", "applying"))
        self.assertEqual(publication.external_blobs(claim), {sha: data})
        journal = self.root / "external.sqlite"
        meta = {"full_name": REPO, "node_id": REPO_ID}
        def send(method, path, body=None):
            if path.endswith("/pulls/9"):
                return {"state": "open", "head": {"ref": BRANCH, "repo": meta, "sha": HEAD},
                        "base": {"ref": "main", "repo": meta}, "number": 9, "html_url": "fixture"}
            if path.endswith("/git/commits/" + HEAD):
                return {"tree": {"sha": "tree"}}
            if path.endswith("/git/trees/tree"):
                return {"tree": [{"path": "composer.lock", "mode": "100644", "type": "blob"}]}
            if path.endswith("/git/blobs"):
                self.assertEqual(base64.b64decode(body["content"], validate=True), data)
                return {"sha": "uploaded-lock"}
            if path.endswith("/git/trees"):
                self.assertEqual(body["tree"][0]["sha"], "uploaded-lock")
                self.assertEqual(body["tree"][1]["content"], "Updated")
                return {"sha": "new-tree"}
            if path.endswith("/git/commits"):
                return {"sha": MERGE}
            if method == "PATCH":
                self.assertEqual(body, {"sha": MERGE, "force": False})
                return {"object": {"sha": MERGE}}
            return meta
        api = Mock(side_effect=send)
        for blobs in ({}, {sha: "YnJva2Vu"}, {sha: "", "extra": ""}):
            with self.assertRaises(ValueError):
                publication.publish_once(dict(claim, worktreeBlobs=blobs), record[1], REPO, REPO_ID, "main", api, journal)
            api.assert_not_called()
        receipt = publication.publish_once(claim, record[1], REPO, REPO_ID, "main", api, journal)
        self.assertEqual(receipt["headSha"], MERGE)
        self.assertEqual(publication.publish_once(claim, record[1], REPO, REPO_ID, "main", Mock(side_effect=AssertionError), journal), receipt)
        publication.complete(self.db, *record, receipt)
        self.assertFalse(publication.stored_blobs(self.db, record[0]))

    def test_vm_publication_reads_the_broker_snapshot_over_its_private_socket(self):
        content = b"lock\n" * 250000
        sha = publication.revision(content)
        endpoint = str(self.root / "broker.sock")
        paths = []
        class Reader(socketserver.StreamRequestHandler):
            def handle(self):
                paths.append(json.loads(self.rfile.readline()))
                self.wfile.write(json.dumps({"size": len(content)}).encode() + b"\n" + content)

        meta = {"node_id": REPO_ID, "full_name": REPO}
        sent = []
        def api(method, path, body=None):
            if path.endswith("/issues/11"):
                return {"number": 11, "state": "open"}
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": BASE}}
            if path.endswith("/git/commits/" + BASE):
                return {"tree": {"sha": "tree"}}
            if path.endswith("/git/trees/tree"):
                return {"tree": []}
            if path.endswith("/git/blobs"):
                self.assertEqual(base64.b64decode(body["content"]), content)
                sent.append(sha)
                return {"sha": "blob"}
            if path.endswith("/git/trees"):
                self.assertEqual(body["tree"], [{"path": "package-lock.json", "mode": "100644", "type": "blob", "sha": "blob"}])
                return {"sha": "new-tree"}
            if path.endswith("/git/commits"):
                return {"sha": HEAD}
            if path.endswith("/git/refs") or "/git/ref/heads/symphony/" in path:
                return {"object": {"sha": HEAD}}
            if path.endswith("/pulls"):
                self.assertIs(body["draft"], True)
                return {"number": 91, "html_url": "fixture/91", "draft": True, "head": {"sha": HEAD}, "base": {"ref": "main"}}
            return meta
        args = {"requestKey": "create-large-lock", "operation": "publish_pull_request", "details": {
                "baseSha": BASE, "message": "Update lock", "title": "Update lock", "body": "Issue 11", "draft": True,
                "files": [{"path": "package-lock.json", "worktreeSha256": sha}]}}
        config = {**CONFIG, "githubPublicationMode": "vm"}
        with socketserver.UnixStreamServer(endpoint, Reader) as server, patch.object(publication, "WORKSPACE_SOCKET", endpoint):
            thread = threading.Thread(target=server.handle_request)
            thread.start()
            try:
                result = publication.submit(self.db, "11", args, config, "generation", "writer", lambda _: api)
            finally:
                thread.join(5)
        self.assertEqual(result["receipt"]["number"], 91)
        self.assertEqual(paths, [{"action": "publication_blob", "workspace": "11", "path": "package-lock.json", "worktreeSha256": sha}])
        self.assertEqual(publication.submit(self.db, "11", args, config, "generation", "writer", lambda _: api), result)
        self.assertEqual(sent, [sha])

    def test_stale_protected_and_oversized_worktree_references_precede_remote_writes(self):
        details = {"number": 9, "message": "Update", "headSha": HEAD, "files": []}
        content = b"x" * publication.MAX_FILE
        sha = publication.revision(content)
        for changes, reader in (([{"path": ".github/workflows/ci.yml", "worktreeSha256": sha}], Mock(side_effect=AssertionError)),
                                ([{"path": "lock", "worktreeSha256": sha}], Mock(return_value=b"changed")),
                                ([{"path": str(i), "worktreeSha256": sha} for i in range(3)], Mock(return_value=content))):
            with self.assertRaises(ValueError):
                publication.propose(self.db, "11", "lock-test", "update_pull_request", dict(details, files=changes), CONFIG, "generation-one",
                                    blob_reader=reader)
        self.assertEqual(self.db.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM worktree_blobs").fetchone()[0], 0)

    def test_followup_commit_preserves_executable_mode_and_only_fast_forwards(self):
        changes = [
            {"path": "scripts/run.sh", "text": "echo verified\n"},
            {"path": "new.md", "text": "fixture"},
        ]
        claimed = self.approved(
            "update_pull_request", {"number": 9, "message": "Update", "headSha": HEAD, "files": changes}
        )
        meta = {"full_name": REPO, "node_id": REPO_ID}
        pr = {
            "number": 9,
            "state": "open",
            "head": {"ref": BRANCH, "repo": meta, "sha": HEAD},
            "base": {"ref": "main", "repo": meta},
            "html_url": "https://github.com/example/fixture/pull/9",
        }
        directory = {"path": "scripts", "type": "tree", "mode": "040000", "sha": "subtree"}
        executable = {"path": "run.sh", "type": "blob", "mode": "100755", "sha": "file"}

        def transport(method, path, body=None):
            if path.endswith("/pulls/9"):
                return pr
            if path.endswith("/git/commits/" + HEAD):
                return {"tree": {"sha": "tree"}}
            if path.endswith("/git/trees/tree"):
                return {"tree": [directory]}
            if path.endswith("/git/trees/subtree"):
                return {"tree": [executable]}
            if method == "POST" and path.endswith("/git/trees"):
                self.assertEqual([entry["mode"] for entry in body["tree"]], ["100755", "100644"])
                return {"sha": "new-tree"}
            if method == "POST" and path.endswith("/git/commits"):
                self.assertEqual(body["parents"], [HEAD])
                return {"sha": MERGE}
            if method == "PATCH":
                self.assertTrue(path.endswith("/git/refs/heads/" + BRANCH))
                self.assertEqual(body, {"sha": MERGE, "force": False})
                return {"object": {"sha": MERGE}}
            self.assertEqual(path, "/repos/" + REPO)
            return meta

        args = claimed["manifest"], claimed["digest"], REPO, REPO_ID, "main"
        self.assertEqual(publication.execute(transport, *args)["headSha"], MERGE)
        executable["mode"] = "120000"
        api = Mock(side_effect=transport)
        with self.assertRaisesRegex(ValueError, "regular files"):
            publication.execute(api, *args)
        self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_read_receipt_exposes_the_real_private_item_to_its_worktree(self):
        claimed = self.approved("read_issue", {"page": 1})
        issue = {
            "number": 11,
            "title": "Issue",
            "body": "Description",
            "state": "open",
            "updated_at": "now",
            "html_url": "https://github.com/example/fixture/issues/11",
            "labels": [],
        }
        api = Mock(side_effect=[{"node_id": REPO_ID, "full_name": REPO}, issue, [{"body": "Started"}]])
        result = publication.execute(api, claimed["manifest"], claimed["digest"], REPO, REPO_ID, "main")
        self.assertEqual(result["item"]["title"], "Issue")
        self.assertEqual(result["item"]["comments"][0]["body"], "Started")
        self.assertNotIn("GITHUB_TOKEN", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
