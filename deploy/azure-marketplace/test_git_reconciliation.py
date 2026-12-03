"""Conformance for Marketplace PR reconciliation with real Git object graphs and ref leases."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from git_reconciliation import MergePlan, RefRejected, open_plan, owned_branch, validate_resolutions


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.remote = self.root / "remote.git"
        self.bare = self.root / "reader.git"
        self.branch = "symphony/issue-12-" + "f" * 32
        self.env = {"PATH": os.defpath, "HOME": str(self.root), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file"}
        self.git(self.source, "init", "-b", "main")
        self.git(self.source, "config", "user.name", "Fixture")
        self.git(self.source, "config", "user.email", "fixture@example.invalid")
        self.edit({"script.sh": "original\n", "obsolete": "original\n"})
        (self.source / "script.sh").chmod(0o755)
        self.ancestor = self.commit("ancestor")
        self.git(self.source, "branch", self.branch)

    def git(self, cwd, *args):
        return subprocess.check_output(["git", *args], cwd=cwd, env=self.env, stderr=subprocess.DEVNULL, text=True).strip()

    def edit(self, files):
        for name, contents in files.items():
            path = self.source / name
            if contents is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents if isinstance(contents, bytes) else contents.encode())

    def commit(self, message):
        self.git(self.source, "add", "-A")
        self.git(self.source, "commit", "--allow-empty", "-m", message)
        return self.git(self.source, "rev-parse", "HEAD")

    def diverge(self, base_files, head_files):
        self.edit(base_files)
        base = self.commit("base")
        self.git(self.source, "checkout", self.branch)
        self.edit(head_files)
        head = self.commit("head")
        self.git(self.root, "clone", "--bare", str(self.source), str(self.remote))
        self.git(self.root, "clone", "--bare", str(self.remote), str(self.bare))
        plan = MergePlan(self.bare, self.env, head, base)
        plan.inspect()
        return plan

    def test_merge_preserves_both_histories_unrelated_files_and_executable_mode(self):
        plan = self.diverge({"script.sh": "base\n", "only-base": "from base\n", "new": "base add\n"},
                            {"script.sh": "head\n", "only-head": "from head\n", "new": "head add\n"})
        self.assertEqual(plan.preview()["conflicts"], ["new", "script.sh"])
        self.assertEqual(plan.preview()["unsupported"], [])
        self.assertIn("<<<<<<<", plan.preview("script.sh")["file"]["text"])
        self.assertEqual(plan.preview("script.sh", "ancestor")["file"]["text"], "original\n")
        self.assertFalse(plan.preview("new", "ancestor")["file"]["exists"])
        self.assertEqual(plan.preview("script.sh", "head")["file"]["text"], "head\n")
        self.assertEqual(plan.preview("script.sh", "base")["file"]["text"], "base\n")
        rows = [{"path": "script.sh", "text": "head and base\n"}, {"path": "new", "take": "head"}]
        repaired = plan.resolve(rows, 7, "main", 1700000000)
        self.assertEqual(repaired, plan.resolve(rows, 7, "main", 1700000000))
        plan.push(self.branch, repaired)
        self.assertEqual(self.git(self.remote, "rev-parse", self.branch), repaired)
        self.assertEqual(self.git(self.remote, "rev-parse", "main"), plan.base)
        self.assertEqual(self.git(self.remote, "show", "-s", "--format=%P", repaired), f"{plan.head} {plan.base}")
        for path, contents in {"script.sh": "head and base", "only-head": "from head", "only-base": "from base", "new": "head add"}.items():
            self.assertEqual(self.git(self.remote, "show", repaired + ":" + path), contents)
        self.assertTrue(self.git(self.remote, "ls-tree", repaired, "script.sh").startswith("100755 blob "))

    def test_diff_check_reports_only_the_prs_changes_including_new_files(self):
        plan = self.diverge({"base-only.txt": "bad on current base  \n"}, {"new file.md": "bad in PR  \n"})
        result = plan.diff_check()
        self.assertEqual((result["exitCode"], result["mergeBaseSha"], result["headSha"], result["baseSha"]),
                         (2, self.ancestor, plan.head, plan.base))
        self.assertIn("new file.md:1: trailing whitespace", result["output"])
        self.assertNotIn("base-only", result["output"])
        self.assertFalse(result["truncated"])
        plan.head = self.ancestor
        self.assertEqual(plan.diff_check()["exitCode"], 0)

    def test_clean_update_then_up_to_date_is_a_noop(self):
        plan = self.diverge({"base-file": "upstream"}, {"head-file": "feature"})
        self.assertEqual(plan.preview()["conflicts"], [])
        new = plan.resolve([], 1, "main", 1700000000)
        plan.push(self.branch, new)
        up_to_date = MergePlan(self.bare, self.env, new, plan.base)
        up_to_date.inspect()
        self.assertEqual(up_to_date.resolve([], 1, "main", 1700000001), new)

    def test_dependabot_ref_fetches_only_pinned_source_and_cannot_push(self):
        initial = self.diverge({"data.csproj": "base package"}, {"data.csproj": "updated package"})
        branch = "dependabot/nuget/src/Package-1.2.3"
        self.git(self.remote, "update-ref", "refs/heads/" + branch, initial.head)
        original_git = MergePlan.git
        def local_origin(plan, *args, **kwargs):
            if args[:3] == ("remote", "add", "origin"):
                self.assertEqual(args[3], "https://github.com/example/fixture.git")
                args = (*args[:3], str(self.remote))
                plan.env["GIT_ALLOW_PROTOCOL"] = "file"
            return original_git(plan, *args, **kwargs)
        with patch.object(MergePlan, "git", local_origin):
            with open_plan("example/fixture", branch, "main", initial.head, initial.base, "fixture", inspect_merge=False) as reader:
                self.assertEqual(reader.source({"path": "data.csproj", "side": "head"})["text"], "updated package")
                self.assertEqual(reader.source({"path": "data.csproj", "side": "base"})["text"], "base package")
                with self.assertRaisesRegex(ValueError, "cannot update"):
                    reader.push(branch, initial.base)
            with self.assertRaisesRegex(ValueError, "Invalid repository"):
                with open_plan("example/fixture", branch, "main", initial.head, initial.base, "fixture"):
                    self.fail("Dependabot refs cannot be opened for reconciliation")
            with self.assertRaisesRegex(ValueError, "head or base moved"):
                with open_plan("example/fixture", branch, "main", initial.base, initial.base, "fixture", inspect_merge=False):
                    self.fail("A stale head cannot be inspected")
        self.assertEqual(self.git(self.remote, "rev-parse", branch), initial.head)

    def test_source_reads_current_private_base_and_published_head_without_a_conflict(self):
        source = "Services/AdminClient.cs"
        plan = self.diverge({source: "record AdminTransaction;\n",
                             "large": b"x" * (256 * 1024 + 1), ".github/workflows/build.yml": "name: Build"},
                            {"Certificates.cs": "record Certificate;\n", "binary": b"\0\xff"})
        self.assertEqual(plan.preview()["conflicts"], [])
        self.assertIn(source, plan.source({})["changedPaths"])
        upstream = plan.source({"path": source, "side": "base"})
        self.assertEqual((upstream["text"], upstream["commit"], upstream["headSha"]),
                         ("record AdminTransaction;\n", plan.base, plan.head))
        self.assertFalse(plan.source({"path": source, "side": "head"})["exists"])
        self.assertEqual(plan.source({"path": "binary", "side": "head"})["base64"], "AP8=")
        self.assertTrue(plan.source({"path": "large"})["tooLarge"])
        self.assertEqual(plan.source({"path": ".github/workflows/build.yml"})["text"], "name: Build")
        self.assertEqual([e["name"] for e in plan.source({"path": "Services"})["entries"]], ["AdminClient.cs"])
        for args in ({"path": "/outside"}, {"path": ".git/config"}, {"path": "../file"},
                     {"path": "large", "offset": 1}, {"offset": -1}, {"path": "large", "side": "ancestor"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                plan.source(args)

    def test_source_paginates_changed_paths_and_directory_entries_without_following_a_symlink(self):
        (self.source / "link").symlink_to("/etc/passwd")
        plan = self.diverge({f"models/{n:02}.cs": "model" for n in range(52)}, {})
        listed = plan.source({"path": "models"})
        self.assertEqual(len(listed["entries"]), 50)
        self.assertEqual([e["name"] for e in plan.source({"path": "models", "offset": listed["nextOffset"]})["entries"]],
                         ["50.cs", "51.cs"])
        changes = plan.source({})
        self.assertEqual(len(changes["changedPaths"]), 50)
        self.assertEqual(plan.source({"offset": changes["nextOffset"]})["nextOffset"], None)
        self.assertEqual(plan.source({"path": "link"})["kind"], "symlink")
        self.assertNotIn("text", plan.source({"path": "link"}))
        self.assertIn("models", [e["name"] for e in plan.source({"path": "."})["entries"]])

    def test_absent_side_deletes_a_file_and_binary_side_preserves_its_bytes(self):
        plan = self.diverge({"obsolete": None, "image": b"base\0"}, {"obsolete": "change", "image": b"head\0"})
        self.assertFalse(plan.preview("obsolete", "base")["file"]["exists"])
        self.assertNotIn("text", plan.preview("image", "head")["file"])
        new = plan.resolve([{"path": "obsolete", "take": "base"}, {"path": "image", "take": "head"}], 1, "main", 1700000000)
        self.assertEqual(self.git(self.bare, "ls-tree", new, "obsolete"), "")
        self.assertEqual(plan.git("cat-file", "blob", new + ":image").stdout, b"head\0")

    def test_invalid_resolutions_and_competing_push_do_not_move_the_branch(self):
        plan = self.diverge({"script.sh": "base"}, {"script.sh": "head"})
        for rows in ([], [{"path": "unrelated", "text": "change"}], [{"path": "script.sh", "text": "<<<<<<< HEAD\n"}],
                     [{"path": "script.sh", "take": "head"}] * 2, [{"path": ".github/workflows/ci.yml", "take": "base"}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                plan.resolve(rows, 1, "main", 1700000000)
        new = plan.resolve([{"path": "script.sh", "take": "head"}], 1, "main", 1700000000)
        # The proposed commit still fast-forwards an older ancestor. Only the exact lease rejects it.
        self.git(self.remote, "update-ref", "refs/heads/" + self.branch, self.ancestor, plan.head)
        with self.assertRaises(RefRejected):
            plan.push(self.branch, new)
        self.assertEqual(self.git(self.remote, "rev-parse", self.branch), self.ancestor)

    def test_conflict_on_protected_file_blocks_the_entire_publication(self):
        path = ".github/workflows/ci.yml"
        plan = self.diverge({path: "upstream"}, {path: "feature"})
        self.assertTrue(plan.preview()["unsupported"])
        with self.assertRaises(ValueError):
            plan.preview(path)
        with self.assertRaises(ValueError):
            plan.resolve([], 1, "main", 1700000000)

    def test_trusted_workflow_conflict_can_be_previewed_and_resolved(self):
        path = ".github/workflows/release.yml"
        plan = self.diverge({path: "name: Base"}, {path: "name: Head"})
        trusted_plan = MergePlan(self.bare, self.env, plan.head, plan.base, trusted={path})
        trusted_plan.inspect()
        self.assertEqual(trusted_plan.preview()["unsupported"], [])
        self.assertEqual(trusted_plan.preview(path, "head")["file"]["text"], "name: Head")
        repaired = trusted_plan.resolve([{"path": path, "text": "name: Release"}], 12, "main", 1700000000)
        self.assertEqual(self.git(self.bare, "show", repaired + ":" + path), "name: Release")

    def test_forks_other_issues_and_unreviewed_revisions_cannot_be_reconciled(self):
        repo = {"node_id": "R_repo"}
        pr = {"state": "open", "head": {"repo": repo, "sha": self.ancestor, "ref": self.branch},
              "base": {"repo": repo, "ref": "main"}}
        self.assertEqual(owned_branch(pr, "R_repo", "main", "12", self.ancestor), self.branch)
        for item, issue, sha in ((pr, "13", self.ancestor), (pr, "12", "a" * 40),
                                 ({**pr, "head": {**pr["head"], "repo": {"node_id": "R_fork"}}}, "12", self.ancestor)):
            with self.assertRaises(ValueError):
                owned_branch(item, "R_repo", "main", issue, sha)
        for rows in ([{"path": "../outside", "text": ""}], [{"path": "a", "take": "ancestor"}], [{"path": "a", "text": "x\0y"}]):
            with self.assertRaises(ValueError):
                validate_resolutions(rows)
