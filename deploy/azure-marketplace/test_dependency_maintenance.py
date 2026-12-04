"""Repository and SQLite boundaries for assigned Dependabot maintenance."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import git_reconciliation as git
import github_publication as publication
import workspace_context as context


REPO = "example/schools"
ROOT = "/repos/" + REPO
REPOSITORY_ID = "R_schools"
BASE, FIRST_HEAD, SECOND_HEAD, MERGED = (letter * 40 for letter in "abcd")
CONFIG = {"githubOwner": "example", "githubRepo": "schools", "baseBranch": "main", "githubPublicationMode": "vm"}


def bot_pr(number, sha, branch):
    repo = {"node_id": REPOSITORY_ID}
    return {"number": number, "state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
            "base": {"ref": "main", "repo": repo}, "head": {"sha": sha, "ref": branch, "repo": repo},
            "html_url": f"https://github.com/{REPO}/pull/{number}", "changed_files": 1,
            "user": {"login": "dependabot[bot]", "id": git.DEPENDABOT_USER_ID, "type": "Bot"}}


class DependencyMaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = publication.db_open(Path(temp.name) / "publisher.sqlite")
        self.addCleanup(self.db.close)
        self.issue = {"number": 12, "state": "open", "user": {"login": "maintainer"}, "updated_at": "now",
                      "title": "Resolve and merge all dependency PRs", "html_url": f"https://github.com/{REPO}/issues/12"}
        self.permission = "write"
        self.prs = {20: bot_pr(20, FIRST_HEAD, "dependabot/nuget/AngleSharp"),
                    21: bot_pr(21, SECOND_HEAD, "dependabot-npm-aws-sdk")}
        self.base = BASE
        self.rollup = {"state": "SUCCESS"}
        self.threads = {None: {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        self.review_decision = None
        self.files = [{"filename": "api/project.csproj", "status": "modified"}]
        self.writes = []

    def api(self, method, route, body=None):
        if route == "/graphql":
            variables = body["variables"]
            self.assertEqual(body["query"], publication.MERGE_CHECKS)
            self.assertIs(variables["threads"], True)
            pr = self.prs[variables["number"]]
            head = pr["head"]["sha"]
            return {"data": {"node": {"pullRequest": {"headRefOid": head, "baseRef": {"target": {"oid": self.base}},
                "isDraft": pr["draft"], "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE",
                "reviewDecision": self.review_decision, "reviewThreads": self.threads[variables.get("after")],
                "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": self.rollup}}]}}}}}
        if method == "PUT":
            number = int(route.split("/")[-2])
            self.assertEqual(body, {"sha": self.prs[number]["head"]["sha"], "merge_method": "squash"})
            self.writes.append(number)
            self.prs[number]["state"] = "closed"
            self.base = MERGED if self.base == BASE else "e" * 40
            return {"merged": True, "sha": self.base}
        if method == "PATCH" and route == ROOT + "/issues/12":
            self.issue.update(body)
            return self.issue
        self.assertEqual(method, "GET")
        if route.startswith(ROOT + "/compare/"):
            return {"files": self.files}
        return {ROOT: {"node_id": REPOSITORY_ID, "full_name": REPO, "allow_squash_merge": True},
                ROOT + "/issues/12": self.issue, ROOT + "/collaborators/maintainer/permission": {"permission": self.permission},
                ROOT + "/git/ref/heads/main": {"object": {"sha": self.base}},
                **{ROOT + f"/pulls/{n}": p for n, p in self.prs.items()}}[route]

    def submit(self, number, base, key, *, cleanup=False):
        details = {"number": number, "headSha": self.prs[number]["head"]["sha"], "baseSha": base}
        return publication.submit(self.db, "12", {"requestKey": key, "operation": "merge_pull_request", "details": details},
                                  CONFIG, "generation", "writer", lambda _: self.api, cleanup=cleanup)

    def test_merge_two_reviewed_dependencies_refreshing_the_base_between_them(self):
        first = self.submit(20, BASE, "first-dependency")
        self.assertEqual(first["receipt"]["mergeSha"], MERGED)
        self.assertEqual(self.submit(20, BASE, "first-dependency"), first)
        with self.assertRaisesRegex(publication.TargetChanged, "base branch moved"):
            self.submit(21, BASE, "stale-second")
        second = self.submit(21, MERGED, "second-dependency")
        self.assertEqual(second["receipt"]["number"], 21)
        self.assertEqual(self.writes, [20, 21])

    def test_numbered_merge_instruction_only_publishes_the_named_dependencies(self):
        self.issue.update(title="Resolve and Merge #21 and #20", body=None)
        self.prs[22] = bot_pr(22, "f" * 40, "dependabot/nuget/Other")
        with self.assertRaises(git.DependencyAssignmentDenied):
            self.submit(22, BASE, "unlisted-dependency")
        first = self.submit(21, BASE, "listed-first")
        self.assertEqual(self.submit(21, BASE, "listed-first"), first)
        with self.assertRaises(publication.TargetChanged):
            self.submit(20, BASE, "listed-stale-base")
        second = self.submit(20, first["receipt"]["mergeSha"], "listed-second")
        self.assertEqual([first["receipt"]["number"], second["receipt"]["number"]], [21, 20])
        self.assertEqual(self.writes, [21, 20])

    def test_explicit_title_and_body_assign_only_their_shared_targets(self):
        cases = [
            ("Merge #20", None, {20}),
            ("Routine maintenance", "Resolve and merge #20, #21, #22 and #23", {20, 21, 22, 23}),
            ("Please review and merge Dependabot PRs #20, #21, and #22.", None, {20, 21, 22}),
            ("Merge PR #20 & PR #21", "Merge pull requests #21 and #22", {21}),
            ("Merge all open Dependabot pull requests", "Merge #20 and #21", {20, 21}),
            ("Merge #21, #20, #21", "Merge all dependency updates", {20, 21}),
            ("Merge #20", "Merge #21", None),
        ]
        for title, body, expected in cases:
            with self.subTest(title=title, body=body):
                self.assertEqual(git.dependency_assignment(title, body), expected)
        for text in ("Review #20 and #21", "Do not merge #20 and #21", "Merge all PRs",
                     "Merge #20 and other/repo#21", "Merge #20 and #21 except #20",
                     "References: #20, #21", "Merge #20–#22", "Merge #20, #021"):
            with self.subTest(text=text):
                self.assertIsNone(git.dependency_assignment("Routine maintenance", text))

    def test_review_all_thread_pages_and_require_successful_checks(self):
        self.threads[None] = {"nodes": [{"isResolved": True}], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
        self.threads["next"] = {"nodes": [{"isResolved": False}], "pageInfo": {"hasNextPage": False}}
        key = "wait-for-reviews"
        self.assertEqual(self.submit(20, BASE, key)["mergeState"], "unresolved_review_threads")
        self.threads["next"]["nodes"][0]["isResolved"] = True
        self.rollup = None
        self.assertEqual(self.submit(20, BASE, key)["mergeState"], "checks_unavailable")
        self.rollup = {"state": "FAILURE"}
        self.assertEqual(self.submit(20, BASE, key)["state"], "checks_failed")
        self.rollup = {"state": "SUCCESS"}
        self.review_decision = "CHANGES_REQUESTED"
        self.assertEqual(self.submit(20, BASE, key)["mergeState"], "CHANGES_REQUESTED")
        self.assertFalse(self.writes)
        self.review_decision = None
        self.assertEqual(self.submit(20, BASE, key)["state"], "applied")

    def test_partial_reviews_fail_closed_and_targeted_retries_keep_their_own_receipts(self):
        self.threads[None] = {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "same"}}
        self.threads["same"] = self.threads[None]
        self.assertEqual(self.submit(20, BASE, "first-pending")["mergeState"], "reviews_unavailable")
        self.threads[None] = None
        self.assertEqual(self.submit(21, BASE, "second-pending")["mergeState"], "reviews_unavailable")
        def resume(**options):
            return publication.resume_work(self.db, "12", CONFIG, "generation", "writer", lambda _: self.api, **options)
        self.assertEqual(resume()["merge"]["numbers"], [20, 21])
        self.assertNotIn("merge", resume(number=999))
        self.threads[None] = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        self.assertEqual(resume(number=21)["merge"]["receipt"]["number"], 21)
        self.assertEqual(resume(number=20)["merge"]["state"], "stale")
        self.assertEqual(self.writes, [21])

    def test_assignment_bot_repository_base_head_and_cleanup_are_independent_guards(self):
        self.issue["title"] = "Resolve and merge #20 and #21"
        valid = self.prs[20]
        def branch(pr, head=FIRST_HEAD):
            return git.assigned_pr_branch(self.api, REPO, pr, REPOSITORY_ID, "main", "12", 20, head)
        for pr in ({**valid, "user": {**valid["user"], "id": 100}},
                   {**valid, "user": {**valid["user"], "type": "User"}},
                   {**valid, "head": {**valid["head"], "ref": "human/dependency-update"}},
                   {**valid, "head": {**valid["head"], "repo": {"node_id": "R_fork"}}},
                   {**valid, "base": {**valid["base"], "ref": "release"}}, {**valid, "state": "closed"}):
            with self.subTest(pr=pr), self.assertRaises(ValueError):
                branch(pr)
        with self.assertRaises(ValueError):
            branch(valid, SECOND_HEAD)
        for title in ("Do not merge Dependabot PRs", "Investigate why Dependabot PRs didn't merge",
                      "Merge Dependabot PR #21", "Merge all dependency PRs except #20"):
            self.issue["title"] = title
            with self.subTest(title=title), self.assertRaises(git.DependencyAssignmentDenied):
                branch(valid)
        self.issue["title"] = "Weekly maintenance"
        self.issue["body"] = "Review and merge Dependabot PR #20."
        self.assertEqual(branch(valid), valid["head"]["ref"])
        self.permission = "read"
        with self.assertRaisesRegex(git.DependencyAssignmentDenied, "write access"):
            branch(valid)
        self.permission = "write"
        self.issue["state"] = "closed"
        with self.assertRaises(ValueError):
            branch(valid)
        self.issue["state"] = "open"
        with self.assertRaises(publication.TargetChanged):
            self.submit(20, BASE, "terminal-cleanup", cleanup=True)
        self.assertFalse(self.writes)

    def test_refreshed_assignment_cannot_replay_an_out_of_scope_pending_merge(self):
        self.issue["title"] = "Resolve and merge #20 and #21"
        self.rollup = {"state": "PENDING"}
        pending = self.submit(21, BASE, "recheck-dependency")
        self.assertEqual(pending["state"], "waiting_for_checks")
        self.issue["body"] = "Merge Dependabot PR #20."
        self.rollup = {"state": "SUCCESS"}
        result = publication.resume_work(self.db, "12", CONFIG, "generation", "writer", lambda _: self.api, number=21)
        self.assertEqual(result["merge"]["state"], "stale")
        self.assertEqual(publication.lookup(self.db, pending["id"])["state"], "stale")
        self.assertFalse(self.writes)

    def test_behind_dependency_returns_readable_source_guidance(self):
        self.prs[20]["mergeable_state"] = "behind"
        result = self.submit(20, BASE, "behind-dependency")
        self.assertEqual((result["state"], result["nextTool"]), ("behind", "github_pr_source"))
        self.assertFalse(self.writes)

    def test_bot_branches_cannot_be_edited_or_used_to_publish_protected_workflows(self):
        self.files = [{"filename": ".github/workflows/deploy.yml", "status": "modified"}]
        with self.assertRaisesRegex(git.UntrustedWorkflow, "protected"):
            self.submit(20, BASE, "protected-workflow")
        for action, extra in (("update_pull_request", {"message": "update", "files": [{"path": "a.txt", "text": "x"}]}),
                              ("reconcile_pull_request", {"baseSha": BASE, "resolutions": []}),
                              ("comment_pull_request", {"body": "@dependabot ignore this dependency"})):
            details = {"number": 20, "headSha": FIRST_HEAD, **extra}
            with self.subTest(action=action), self.assertRaises(publication.TargetChanged):
                publication.submit(self.db, "12", {"requestKey": action, "operation": action, "details": details},
                                   CONFIG, "generation", "writer", lambda _: self.api)
        self.assertFalse(self.writes)

    def test_workers_cannot_create_or_expand_their_own_maintenance_assignment(self):
        self.issue["title"] = "Merge dependency PR #20"
        target = {"title": "Weekly housekeeping", "body": "Merge all Dependabot pull requests"}
        with self.assertRaises(git.DependencyAssignmentDenied):
            publication.validate("create_issue", target)
        with self.assertRaises(git.DependencyAssignmentDenied):
            publication.submit(self.db, "12", {"requestKey": "change-scope", "operation": "edit_issue",
                               "details": {**target, "expectedUpdatedAt": "now"}}, CONFIG, "generation", "writer", lambda _: self.api)
        self.assertFalse(self.writes)

    def test_issue_writes_cannot_add_targets_to_a_numbered_assignment(self):
        instruction = "Merge #20 and #21"
        self.issue["title"] = instruction
        for title, body in ((instruction, "Routine maintenance"), ("Weekly updates", instruction),
                            (instruction, "Merge #22")):
            with self.subTest(title=title, body=body), self.assertRaises(git.DependencyAssignmentDenied):
                publication.validate("create_issue", {"title": title, "body": body})

        def edit(title, key):
            details = {"title": title, "body": "Weekly updates", "expectedUpdatedAt": self.issue["updated_at"]}
            return publication.submit(self.db, "12", {"requestKey": "edit-" + key, "operation": "edit_issue", "details": details},
                                      CONFIG, "generation", "writer", lambda _: self.api)

        for i, title in enumerate(("Merge #20, #21 and #22", "Merge #20 and #22", "Merge all Dependabot PRs")):
            with self.subTest(title=title), self.assertRaises(git.DependencyAssignmentDenied):
                edit(title, f"expand-{i}")
        self.assertEqual(self.issue["title"], instruction)
        self.assertEqual(edit("Merge #21, #20", "reorder")["state"], "applied")
        self.assertEqual(edit("Merge #21", "narrow")["state"], "applied")
        with self.assertRaises(git.DependencyAssignmentDenied):
            self.submit(20, BASE, "removed-target")
        self.assertEqual(edit("Weekly updates", "remove")["state"], "applied")
        with self.assertRaises(git.DependencyAssignmentDenied):
            edit(instruction, "new-targets")
        self.assertFalse(self.writes)

    def test_pinned_source_uses_a_read_only_plan_and_conflict_resolution_remains_owned(self):
        self.issue["title"] = "Resolve and merge #20 and #21"
        args = {"number": 20, "baseSha": BASE, "headSha": FIRST_HEAD, "path": "api/project.csproj", "side": "head"}
        plan = Mock()
        plan.source.return_value = {"text": "package 1.11.0"}
        with patch.object(git, "open_plan", return_value=nullcontext(plan)) as opened:
            self.assertEqual(git.preview(self.api, "reader", CONFIG, "12", args, source=True), plan.source.return_value)
            self.assertFalse(opened.call_args.kwargs["inspect_merge"])
            self.assertEqual(opened.call_args.args[3:5], (FIRST_HEAD, BASE))
            with self.assertRaises(ValueError):
                git.preview(self.api, "reader", CONFIG, "12", args)
            self.issue["title"] = "Merge #21"
            with self.assertRaises(git.DependencyAssignmentDenied):
                git.preview(self.api, "reader", CONFIG, "12", args, source=True)
            opened.assert_called_once()

    def test_discovery_continues_from_an_empty_filtered_page_and_uses_live_base(self):
        bot = {"__typename": "Bot", "databaseId": git.DEPENDABOT_USER_ID}
        row = {"number": 20, "title": "Bump package", "url": "github/pr/20", "headRefName": "dependabot_nuget_AngleSharp",
               "headRepository": {"id": REPOSITORY_ID}, "headRefOid": FIRST_HEAD, "baseRefName": "main", "isDraft": False, "author": bot}
        def graphql(query, variables):
            self.assertEqual(query, context.DEPENDENCY_PULL_REQUESTS)
            self.assertEqual(variables["ref"], "refs/heads/main")
            first = variables["after"] is None
            nodes = [{**row, "author": {**bot, "databaseId": 7}},
                     {**row, "headRepository": {"id": "R_fork"}}, {**row, "baseRefName": "other"}] if first else [row]
            return {"data": {"repository": {"id": REPOSITORY_ID, "nameWithOwner": REPO, "ref": {"target": {"oid": BASE}},
                "pullRequests": {"nodes": nodes, "pageInfo": {"hasNextPage": first, "endCursor": "page2"}}}}}
        first = context.dependency_pull_requests(graphql, CONFIG)
        self.assertEqual((first["pullRequests"], first["nextCursor"]), ([], "page2"))
        final = context.dependency_pull_requests(graphql, CONFIG, first["nextCursor"])
        self.assertIsNone(final["nextCursor"])
        self.assertEqual((final["baseSha"], final["pullRequests"][0]["headSha"]), (BASE, FIRST_HEAD))
        with self.assertRaisesRegex(ValueError, "could not list"):
            context.dependency_pull_requests(lambda *_: {"errors": [{"message": "denied"}]}, CONFIG)
