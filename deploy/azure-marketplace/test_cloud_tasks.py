"""Codex Cloud delegation through the operator catalog and the issue-scoped task journal."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "container"))
import cloud_tasks as cloud
from workspace_config import validate_catalog

URL = "https://chatgpt.com/codex/tasks/task_fixture"


class CloudTaskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.target = {"id": "build", "name": "CI", "environmentId": "Published environment",
                       "branch": "release/next", "allowWorkers": True}
        self.catalog = {"mcpServers": {}, "webHosts": [], "developmentEnvironments": {"cloud": [self.target]}}
        self.invoke = Mock(return_value=(URL + "\n", False))

    def operate(self, action="submit", issue="42", key="same-request", prompt="--explain the tests", **extra):
        args = {"action": action, "target": "build", **extra}
        if action != "list":
            args["requestKey"] = key
        if action == "submit":
            args["prompt"] = prompt
        return cloud.operate(args, issue=issue, catalog=self.catalog, home=self.home, invoke=self.invoke)

    def test_account_is_selected_from_private_persisted_profile(self):
        with self.assertRaisesRegex(ValueError, "Connect a ChatGPT"):
            cloud.account_home(self.home)
        account = uuid.uuid4()
        root = self.home / "symphony-chatgpt"
        profile = root / account.hex
        profile.mkdir(parents=True)
        (root / "active.json").write_text(json.dumps({"Id": str(account)}))
        with self.assertRaisesRegex(ValueError, "Reconnect"):
            cloud.account_home(self.home)
        (profile / "auth.json").write_text("{}")
        self.assertEqual(cloud.account_home(self.home), profile)
        (profile / "auth.json").unlink()
        (profile / "auth.json").symlink_to(root / "active.json")
        with self.assertRaisesRegex(ValueError, "Reconnect"):
            cloud.account_home(self.home)

    def test_only_saved_target_and_branch_own_the_receipt(self):
        self.assertEqual(validate_catalog(self.catalog), self.catalog)
        receipt = self.operate()
        self.assertEqual(receipt, {"url": URL, "requestKey": "same-request"})
        self.invoke.assert_called_once_with(self.home, ["exec", "--env", "Published environment", "--branch", "release/next", "-"], "--explain the tests")
        self.assertEqual(self.operate(), receipt)
        with self.assertRaisesRegex(ValueError, "different task"):
            self.operate(prompt="A different prompt")
        for action in ("status", "diff"):
            self.invoke.return_value = ("result text", True)
            self.assertEqual(self.operate(action), {**receipt, "text": "result text", "truncated": True})
            self.invoke.assert_called_with(self.home, [action, "task_fixture"], limit=cloud.MAX_DIFF)
            with self.assertRaisesRegex(ValueError, "does not belong"):
                self.operate(action, issue="43")
        self.target["branch"] = "develop"
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.operate("status")
        self.assertNotIn(b"--explain", (self.home / "symphony-cloud-tasks.sqlite").read_bytes())

    def test_workers_need_opt_in_cannot_list_and_cannot_supply_remote_parameters(self):
        with self.assertRaisesRegex(ValueError, "enabled for"):
            self.operate("list")
        for extra in ({"branch": "other"}, {"environmentId": "foreign"}, {"url": URL}):
            with self.assertRaisesRegex(ValueError, "Invalid"):
                self.operate(**extra)
        self.target["allowWorkers"] = False
        with self.assertRaisesRegex(ValueError, "enabled for"):
            self.operate()
        self.assertEqual(self.operate(issue=None)["url"], URL)
        with self.assertRaisesRegex(ValueError, "assigned GitHub issue"):
            self.operate(issue="../other")
        for branch in ("--help", "../../main", "refs/foo.lock", "a//b"):
            self.target["branch"] = branch
            with self.assertRaisesRegex(ValueError, "Git branch"):
                validate_catalog(self.catalog)

    def test_operator_lists_only_bounded_valid_task_urls(self):
        self.invoke.return_value = (json.dumps({"tasks": [None, {"url": "https://example.com/codex/tasks/x"},
            *[{"url": URL, "title": "Remote task", "status": "ready", "updated_at": "2026-10-01T10:00:00Z"}]*11]}), False)
        tasks = self.operate("list", issue=None)["tasks"]
        self.assertEqual(len(tasks), 8)
        self.assertEqual(tasks[0]["url"], URL)
        self.invoke.assert_called_once_with(self.home, ["list", "--env", "Published environment", "--limit", "10", "--json"])

    def test_uncertain_or_concurrent_submissions_are_never_resubmitted(self):
        entered, release = Event(), Event()
        def submit(*_):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("Timed out waiting for test")
            return URL, False
        self.invoke.side_effect = submit
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.operate)
            self.assertTrue(entered.wait(5))
            try:
                with self.assertRaisesRegex(ValueError, "in progress"):
                    self.operate()
            finally:
                release.set()
            self.assertEqual(first.result()["url"], URL)
        self.assertEqual(self.operate()["url"], URL)
        self.invoke.assert_called_once()
        self.invoke.side_effect = None
        self.invoke.return_value = ("https://example.com/unverified", False)
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.operate(key="unknown-outcome")
        with self.assertRaisesRegex(ValueError, "unknown"):
            self.operate(key="unknown-outcome")
        self.assertEqual(self.invoke.call_count, 2)

    def test_cli_arguments_and_output_limit_at_process_boundary(self):
        real_popen = subprocess.Popen
        def fixture(args, **opts):
            self.assertEqual(args[:5], ["/opt/symphony-cloud-cli/node_modules/.bin/codex", "-c", 'cli_auth_credentials_store="file"', "cloud", "exec"])
            self.assertEqual(opts["env"]["CODEX_HOME"], str(self.home))
            self.assertEqual(opts["env"]["CODEX_CLOUD_TASKS_BASE_URL"], "https://chatgpt.com/backend-api")
            self.assertFalse({"OPENAI_API_KEY", "GITHUB_TOKEN", "CODEX_API_KEY"} & opts["env"].keys())
            self.assertNotEqual(opts["cwd"], self.home)
            return real_popen([sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read() + 'x'*65536)"], **opts)
        with patch.dict(os.environ, {"GITHUB_TOKEN": "fixture", "OPENAI_API_KEY": "fixture", "CODEX_CLOUD_TASKS_BASE_URL": "http://example.invalid"}), \
             patch.object(cloud.subprocess, "Popen", side_effect=fixture):
            self.assertEqual(cloud.run_cli(self.home, ["exec", "--env", "id", "--branch", "main", "-"], "--input", limit=10),
                             ("--inputxxx", True))
