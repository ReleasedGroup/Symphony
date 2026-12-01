import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import workspace_broker as broker
import workspace_context as context

HERE = Path(__file__).resolve().parent
CONTAINER = HERE.parent / "container"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, CONTAINER / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


files = load("worker_files", "workspace-files.py")
config = load("worker_config", "workspace_config.py")
mcp = load("worker_mcp", "workspace-mcp.py")


class WorkspaceWorkerTests(unittest.TestCase):
    def test_current_source_reads_use_the_repository_context_socket(self):
        arguments = {"number": 118, "headSha": "a" * 40, "baseSha": "b" * 40, "path": "AdminClient.cs", "side": "base"}
        with patch.object(mcp.socket, "socket") as sock:
            connection = sock.return_value.__enter__.return_value
            connection.makefile.return_value.__enter__.return_value.readline.return_value = b'{"result":{"text":"AdminTransaction"}}\n'
            self.assertEqual(mcp.call("33", "github_pr_source", arguments)["result"]["text"], "AdminTransaction")
            connection.connect.assert_called_once_with("/run/symphony-workspace/context.sock")
            self.assertEqual(json.loads(connection.sendall.call_args.args[0]),
                             {"workspace": "33", "action": "github_pr_source", "arguments": arguments})

    def test_dependency_discovery_and_targeted_retries_route_through_the_workspace_mcp(self):
        module = load("dependency_mcp", "workspace-mcp.py")
        advertised = {tool["name"]: tool["inputSchema"] for tool in module.TOOLS}
        self.assertIn("cursor", advertised["github_dependency_pull_requests"]["properties"])
        self.assertIn("number", advertised["github_resume_work"]["properties"])
        for name, args, channel in (("github_dependency_pull_requests", {"cursor": "next"}, "context.sock"),
                                    ("github_resume_work", {"number": 20}, "publication.sock")):
            with self.subTest(name=name), patch("socket.socket") as client:
                peer = client.return_value.__enter__.return_value
                peer.makefile.return_value.__enter__.return_value.readline.return_value = b'{"result":{}}\n'
                module.call("12", name, args)
                self.assertTrue(peer.connect.call_args.args[0].endswith(channel))
                request = json.loads(peer.sendall.call_args.args[0])
                self.assertEqual((request["workspace"], request["action"], request["arguments"]), ("12", name, args))

    def test_codex_discovers_check_logs_and_reads_them_through_the_context_socket(self):
        arguments = {"number": 17, "headSha": "a" * 40, "jobId": 141814949812}
        frames = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                   "params": {"name": "github_check_logs", "arguments": arguments}}]
        stdin = io.TextIOWrapper(io.BytesIO("".join(json.dumps(f) + "\n" for f in frames).encode()))
        stdout = io.StringIO()
        with patch.object(mcp.sys, "stdin", stdin), patch.object(mcp.sys, "stdout", stdout), patch.object(mcp.socket, "socket") as sock:
            connection = sock.return_value.__enter__.return_value
            connection.makefile.return_value.__enter__.return_value.readline.return_value = b'{"result":{"log":"error NU1605"}}\n'
            mcp.serve("17")
        listed, called = [json.loads(line)["result"] for line in stdout.getvalue().splitlines()]
        schema = next(t["inputSchema"] for t in listed["tools"] if t["name"] == "github_check_logs")
        self.assertEqual(schema["required"], ["number", "headSha"])
        connection.connect.assert_called_once_with("/run/symphony-workspace/context.sock")
        self.assertEqual(json.loads(connection.sendall.call_args.args[0]),
                         {"workspace": "17", "action": "github_check_logs", "arguments": arguments})
        self.assertFalse(called["isError"])
        self.assertEqual(json.loads(called["content"][0]["text"]), {"log": "error NU1605"})

    def test_conflict_preview_only_defers_the_worker_for_unsupported_resolutions(self):
        frame = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": "github_merge_conflicts", "arguments": {"number": 3, "headSha": "a"*40, "baseSha": "b"*40}}}
        for unsupported in ([], ["protected path or non-regular file"]):
            stdin = io.TextIOWrapper(io.BytesIO((json.dumps(frame) + "\n").encode()))
            stdout = io.StringIO()
            preview = {"result": {"conflicts": ["file"], "unsupported": unsupported}}
            with patch.object(mcp.sys, "stdin", stdin), patch.object(mcp.sys, "stdout", stdout), patch.object(mcp, "call", return_value=preview):
                mcp.serve("11")
            result = json.loads(stdout.getvalue())["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(result.get("structuredContent"), {"symphonyMergeState": "unsupported_conflict"} if unsupported else None)

    def test_upgrade_only_replaces_the_previous_stock_codex_instructions(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance, baseline = Path(tmp) / 'config.toml', Path(tmp) / 'installed.toml'
            previous = ('developer_instructions = ' + json.dumps(config.PREVIOUS_INSTRUCTIONS)).encode()
            current = b'developer_instructions = "Follow the installed Worker instructions."'
            baseline.write_bytes(current)
            rest = b'# custom settings\r\nmodel = "fixture"\r\n'
            instance.write_bytes(rest + previous + b'\r\n')
            config.upgrade_default_instructions(instance, baseline)
            self.assertEqual(instance.read_bytes(), rest + current + b'\r\n')
            custom = rest + b'developer_instructions = "My workflow"\n'
            instance.write_bytes(custom)
            config.upgrade_default_instructions(instance, baseline)
            self.assertEqual(instance.read_bytes(), custom)

    def test_instance_config_inherits_web_search_and_requires_approved_mcp(self):
        module = load("instance_config_test", "workspace_config.py")
        baseline = {"model_provider": "marketplace_openai", "mcp_servers": {"symphony_workspace": {"required": True}}}
        catalog = module.read_catalog(HERE / "tool-catalog.json")
        original = 'model_provider = "marketplace_openai"\n[mcp_servers.symphony_workspace]\nrequired = true\n'
        settings = 'model = "fixture"\nweb_search = "disabled"\n' + original + (
            '[mcp_servers.openai_docs]\nurl = "https://developers.openai.com/mcp"\nenabled_tools = ["fetch_openai_doc"]\n')
        config = module.validate_instance(settings, baseline, catalog)
        self.assertEqual(module.overrides(module.DEFAULT, catalog, config["web_search"]), ["-c", 'web_search="disabled"'])
        for invalid in (settings.replace("required = true", "required = false"),
                        settings.replace("https://developers.openai.com/mcp", "https://different.example/mcp"),
                        settings.replace("fetch_openai_doc", "unknown_tool"), 'profile = "different"\n' + settings):
            with self.assertRaises(ValueError):
                module.validate_instance(invalid, baseline, catalog)

    def test_only_operator_catalog_can_grant_exact_workflow_paths(self):
        legacy = {"mcpServers": {}, "webHosts": []}
        valid = [".github/workflows/cd-release.yml", ".github/workflows/CI.yaml"]
        self.assertEqual(config.validate_catalog(legacy), legacy)
        self.assertEqual(config.validate_catalog({**legacy, "trustedWorkflowPaths": valid})["trustedWorkflowPaths"], valid)
        for paths in (None, valid[0], [None], valid * 2, ["README.md"], [".github/workflows/*.yml"],
                      [".GitHub/workflows/CI.yaml"], [".github/workflows/nested/ci.yml"], [".github/workflows/../ci.yml"],
                      [".github/workflows/ci.yml "], [".github/workflows"], [".github/workflows/ci.json"]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                config.validate_catalog({**legacy, "trustedWorkflowPaths": paths})
        with self.assertRaises(ValueError):
            config.overrides('trustedWorkflowPaths = [".github/workflows/ci.yml"]', legacy)

    def test_unattended_mcp_policy_follows_the_effective_instance_and_issue_tool_choices(self):
        catalog = config.read_catalog(HERE / "tool-catalog.json")
        installed = {"symphony_workspace": {"required": True}, "openai_docs": {"enabled_tools": ["fetch_openai_doc"]}}
        def approval(server):
            return f'mcp_servers.{server}.default_tools_approval_mode="approve"'
        saved = {name: dict(settings) for name, settings in installed.items()}
        args = config.overrides(config.DEFAULT, catalog, instance_servers=installed)
        self.assertIn(approval("symphony_workspace"), args)
        self.assertIn(approval("openai_docs"), args)
        self.assertNotIn(approval("microsoft_learn"), args)
        issue = '[mcp_servers.openai_docs]\nenabled=false\n[mcp_servers.microsoft_learn]\nenabled_tools=["microsoft_docs_search"]'
        args = config.overrides(issue, catalog, instance_servers=installed)
        self.assertNotIn(approval("openai_docs"), args)
        self.assertIn("mcp_servers.openai_docs.enabled=false", args)
        self.assertIn(approval("microsoft_learn"), args)
        self.assertIn('mcp_servers.microsoft_learn.enabled_tools=["microsoft_docs_search"]', args)
        self.assertEqual(installed, saved)
        with self.assertRaisesRegex(ValueError, "operator catalog"):
            config.overrides('[mcp_servers.unlisted]\nenabled=true', catalog, instance_servers=installed)

    def test_file_edits_preserve_modes_and_reject_stale_revisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files.operate(root, "make_directory", {"path": "src"})
            create = {"path": "src/app.py", "text": "original\n", "expectedRevision": None}
            result = files.operate(root, "write_file", create)
            (root / create["path"]).chmod(0o750)
            self.assertEqual(files.operate(root, "read_file", {"path": create["path"]})["text"], "original\n")
            self.assertEqual(files.operate(root, "list_directory", {"path": "src"})["entries"], ["app.py"])
            with self.assertRaises(ValueError):
                files.operate(root, "write_file", create)
            updated = files.operate(root, "write_file", dict(create, text="modified", expectedRevision=result["revision"]))
            self.assertEqual((root / create["path"]).stat().st_mode & 0o777, 0o750)
            with self.assertRaises(ValueError):
                files.operate(root, "delete_file", {"path": create["path"], "expectedRevision": result["revision"]})
            files.operate(root, "delete_file", {"path": create["path"], "expectedRevision": updated["revision"]})
            self.assertFalse((root / create["path"]).exists())

    def test_binary_files_round_trip_and_images_are_returned_to_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            value = base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode()
            written = files.operate(tmp, "write_file", {"path":"sample.png", "text":value, "encoding":"base64", "expectedRevision":None})
            image = files.operate(tmp, "read_file", {"path":"sample.png", "encoding":"image"})
            self.assertEqual(image, {"kind":"image","mimeType":"image/png","data":value, **written})
            self.assertEqual(files.operate(tmp, "read_file", {"path":"sample.png","encoding":"base64"})["text"], value)

    def test_sibling_links_metadata_and_special_files_are_inaccessible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "issue"
            root.mkdir()
            outside = root.parent / "sibling"
            outside.write_text("untouched")
            (root / "point").symlink_to(outside)
            (root / "parent").symlink_to(root.parent, target_is_directory=True)
            os.link(outside, root / "hard")
            os.mkfifo(root / "pipe")
            for path in ("../sibling", "/etc/passwd", ".git", ".codex/config.toml", "a/.agents/p", "point", "parent/sibling", "hard", "pipe"):
                with self.subTest(path=path):
                    for action in ("read_file", "write_file"):
                        with self.assertRaises((ValueError, OSError)):
                            files.operate(root, action, {"path": path, "text": "bad", "expectedRevision": None})
            self.assertEqual(outside.read_text(), "untouched")

    def test_broker_pins_one_worktree_and_separates_checks_from_write_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "workspaces/worktrees/issue-106").mkdir(parents=True)
            (root / "workspaces/worktrees/redirect").symlink_to(root)
            for key in ("..", "issue-106,readonly", "redirect", "issue-106/../sibling"):
                with self.assertRaises((ValueError, OSError)):
                    broker.assigned_subpath(root, key)
            with patch.object(broker.subprocess, "check_output", return_value=tmp), patch.object(broker, "run_container") as run:
                run.return_value = (0, b'{"result":{"ok":true}}', False)
                broker.execute({"workspace":"issue-106", "action":"write_file", "arguments":{}}, None, 1655, "fixture")
                command = run.call_args.args[0]
                mount = command[command.index("--mount") + 1]
                self.assertIn("volume-subpath=workspaces/worktrees/issue-106", mount)
                self.assertNotIn("readonly", mount)
                self.assertEqual(command[command.index("--network") + 1], "none")
                self.assertEqual(command[command.index("--cap-drop") + 1], "ALL")
                self.assertIn("no-new-privileges", command)
                self.assertNotIn("/var/run/docker.sock", str(command))
                self.assertNotIn("GITHUB_TOKEN", str(command))
                run.return_value = (2, b"offline check failed", False)
                check = {"workspace":"issue-106", "action":"run_check", "arguments":{"check":"node_test"}}
                self.assertEqual(broker.execute(check, None, 1655, "fixture")["exitCode"], 2)
                command = run.call_args.args[0]
                self.assertIn(",readonly", command[command.index("--mount") + 1])
                self.assertNotIn(broker.NUGET_SOCKET, str(command))
                self.assertIn("fixture", command)
                with self.assertRaises(ValueError):
                    broker.execute(dict(check, arguments={"check":"shell"}), None, 1655, "fixture")

    def test_dotnet_restores_then_tests_offline_on_the_same_private_volume(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "workspaces/worktrees/42").mkdir(parents=True)
            request = {"workspace": "42", "action": "run_check",
                       "arguments": {"check": "dotnet_test", "target": "Tests/Unit.csproj"}}
            with patch.object(broker.subprocess, "check_output", return_value=directory), patch.object(
                    broker.subprocess, "run") as docker, patch.object(broker, "run_container") as run:
                run.side_effect = [(0, b"restored", False), (0, b"passed", False)]
                reply = broker.execute(request, None, 1000, "installed-image")
                self.assertEqual(reply, {"exitCode": 0, "phase": "test", "output": "passed", "truncated": False})
                restore, test = [invocation.args for invocation in run.call_args_list]
                self.assertTrue(0 < test[4] <= restore[4] <= broker.DOTNET_CHECK_SECONDS)
                scratch = docker.call_args_list[0].args[0][-1]
                self.assertEqual(docker.call_args_list[-1].args[0], ["docker", "volume", "rm", scratch])
                for command in (restore[0], test[0]):
                    self.assertIn(f"type=volume,source={scratch},target=/opt/symphony-check", command)
                    self.assertEqual(command[command.index("--network") + 1], "none")
                    self.assertEqual(command[command.index("--pull") + 1], "never")
                    self.assertEqual(command[command.index("--cap-drop") + 1], "ALL")
                    self.assertIn("installed-image", command)
                    self.assertEqual(command[-1], "Tests/Unit.csproj")
                    self.assertNotIn("GITHUB_TOKEN", str(command))
                self.assertIn(",readonly", restore[0][restore[0].index("--mount", restore[0].index("--mount") + 1) + 1])
                self.assertIn(broker.NUGET_SOCKET, str(restore[0]))
                self.assertNotIn(broker.NUGET_SOCKET, str(test[0]))
                self.assertNotIn(broker.DATA_VOLUME, str(test[0]))

                for failure in ((1, b"error NU1301", False), TimeoutError(), ConnectionError()):
                    with self.subTest(failure=failure):
                        run.reset_mock()
                        run.side_effect = [failure]
                        if isinstance(failure, ConnectionError):
                            with self.assertRaises(ConnectionError):
                                broker.execute(request, None, 1000, "installed-image")
                        else:
                            reply = broker.execute(request, None, 1000, "installed-image")
                            self.assertEqual(reply["phase"], "restore")
                            self.assertEqual(reply["exitCode"], 124 if isinstance(failure, TimeoutError) else 1)
                        self.assertEqual(run.call_count, 1)
                        self.assertEqual(docker.call_args.args[0][:3], ["docker", "volume", "rm"])

    def test_playwright_restores_only_requested_feeds_and_runs_browsers_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "workspaces/worktrees/53").mkdir(parents=True)
            args = {"check": "playwright_test", "target": "browser/core.test.cjs", "npmProject": "ui", "dotnetTarget": "App.sln"}
            with patch.object(broker.subprocess, "check_output", return_value=directory), patch.object(
                    broker.subprocess, "run") as docker, patch.object(broker, "run_container") as run:
                run.side_effect = [(0, b"restored", False), (1, b"Firefox failed", False)]
                result = broker.execute({"workspace": "53", "action": "run_check", "arguments": args}, None, 1655, "image")
                self.assertEqual(result, {"exitCode": 1, "phase": "test", "output": "Firefox failed", "truncated": False})
                restore, test = [call.args[0] for call in run.call_args_list]
                for command in (restore, test):
                    self.assertEqual(command[command.index("--network") + 1], "none")
                    self.assertIn("no-new-privileges", command)
                    self.assertIn("--shm-size", command)
                    self.assertNotIn("GITHUB_TOKEN", str(command))
                    self.assertEqual(json.loads(command[-1])["target"], args["target"])
                for mounted in (broker.NPM_SOCKET, broker.NUGET_SOCKET, "volume-subpath=workspaces/worktrees/53"):
                    self.assertIn(mounted, str(restore))
                    self.assertNotIn(mounted, str(test))
                self.assertEqual(docker.call_args_list[-1].args[0][1:3], ["volume", "rm"])
                run.reset_mock()
                run.side_effect = [(0, b"copied", False), (0, b"passed", False)]
                broker.execute({"workspace": "53", "action": "run_check", "arguments": {"check": "playwright_test"}}, None, 1655, "image")
                self.assertNotIn(broker.NPM_SOCKET, str(run.call_args_list))
                self.assertNotIn(broker.NUGET_SOCKET, str(run.call_args_list))

    def test_playwright_targets_are_worktree_paths(self):
        for extra in ({"target": "/tmp/proof.test.js"}, {"target": "../other/playwright.config.ts"}, {"target": "script.sh"},
                      {"npmProject": "/work"}, {"npmProject": "other/../ui"}, {"dotnetTarget": "script.js"}, {"command": "npm"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                broker.project_options({"check": "playwright_test", **extra}, True)
        options = broker.project_options({"check": "playwright_test", "target": "./playwright.config.mts", "npmProject": "."}, True)
        self.assertEqual(options, {"target": "playwright.config.mts", "npmProject": "."})

    def test_check_target_is_limited_to_relative_dotnet_projects_and_solutions(self):
        for check, target in (("node_test", "Test.csproj"), ("dotnet_test", "../sibling/Test.csproj"),
                              ("dotnet_build", "/Test.csproj"), ("dotnet_test", "folder//Test.csproj"),
                              ("dotnet_test", "test.sh"), ("dotnet_test", None), ("dotnet_test", "-test\n.csproj")):
            with self.subTest(check=check, target=target), self.assertRaises(ValueError):
                broker.execute({"workspace": "42", "action": "run_check", "arguments": {"check": check, "target": target}},
                               None, 1000, "fixture")

    def test_config_toml_survives_restart_and_only_enables_reviewed_mcp_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_path = HERE / "tool-catalog.json"
            initial = config.tool_config("issue-106", root=root, catalog_path=catalog_path)
            toml = 'web_search="cached"\n[mcp_servers.openai_docs]\nurl="https://developers.openai.com/mcp"\nenabled_tools=["search_openai_docs"]\n'
            updated = config.tool_config("issue-106", {"text":toml, "expectedRevision":initial["revision"]}, root, catalog_path)
            self.assertEqual(updated, config.tool_config("issue-106", root=root, catalog_path=catalog_path))
            self.assertEqual(toml, (root / "issue-106/config.toml").read_text())
            self.assertEqual(initial, config.tool_config("issue-107", root=root, catalog_path=catalog_path))
            options = config.overrides(toml, config.read_catalog(catalog_path))
            self.assertIn('mcp_servers.openai_docs.enabled_tools=["search_openai_docs"]', options)
            with self.assertRaises(ValueError):
                config.tool_config("issue-106", {"text":toml, "expectedRevision":initial["revision"]}, root, catalog_path)
            for denied in ('sandbox_mode="invalid"', '[mcp_servers.openai_docs]\ncommand="/bin/example"',
                           '[mcp_servers.openai_docs]\nurl="https://example.invalid/mcp"',
                           '[mcp_servers.unknown]\nenabled=true', '[mcp_servers.openai_docs]\nenabled_tools=["unapproved"]'):
                with self.assertRaises(ValueError):
                    config.tool_config("issue-106", {"text":denied, "expectedRevision":updated["revision"]}, root, catalog_path)
            self.assertEqual(updated, config.tool_config("issue-106", root=root, catalog_path=catalog_path))

    def test_github_only_reads_the_configured_repository_and_public_web_gets_no_credentials(self):
        calls = []
        def github(url, hosts, headers, payload=None):
            calls.append((url, hosts, headers))
            if payload is not None:
                self.assertEqual(url, 'https://api.github.com/graphql')
                data = {'data': {'repository': {'id':'R_local', 'issue': {'closedByPullRequestsReferences':
                        {'nodes': [], 'pageInfo': {'hasNextPage': False}}}}}}
                return url, 'application/json', json.dumps(data).encode()
            data = [] if "comments?" in url else {"number":106,"title":"Marketplace","labels":[]}
            return url, "application/json", json.dumps(data).encode()
        with patch.object(context, "fetch", side_effect=github):
            result = context.github_context("github_issue", 106, {"githubOwner":"ReleasedGroup","githubRepo":"Symphony"}, "fixture")
            self.assertEqual(result["title"], "Marketplace")
            self.assertIsNone(result["nextPage"])
            self.assertEqual(result["linkedPullRequests"], [])
            context.github_context("github_issue", 106, {"githubOwner":"ReleasedGroup","githubRepo":"Symphony"}, "fixture", page=2)
            self.assertTrue(calls[-2][0].endswith("page=2"))
            self.assertTrue(all((url.startswith("https://api.github.com/repos/ReleasedGroup/Symphony/issues/106") or
                                 url == "https://api.github.com/graphql") and
                                hosts == {"api.github.com"} and headers["Authorization"] == "Bearer fixture" for url,hosts,headers in calls))
        with patch.object(context, "fetch", return_value=("https://docs.github.com/", "text/html", b"<p>public</p><script>ignored</script>")) as fetch:
            result = context.read_web("https://docs.github.com/", {"docs.github.com"})
            self.assertEqual(result["text"], "public")
            self.assertEqual(len(fetch.call_args.args), 2)
        for url in ("http://docs.github.com", "https://account@docs.github.com", "https://169.254.169.254", "https://docs.github.com:8080"):
            with self.assertRaises(ValueError):
                context.fetch(url, {"docs.github.com"})
        with patch.object(context.socket, "getaddrinfo", return_value=[(2,1,6,"",("127.0.0.1",443))]):
            with self.assertRaises(ValueError):
                context.fetch("https://docs.github.com/", {"docs.github.com"})

    def test_linked_prs_and_current_head_checks_survive_worker_restarts(self):
        head = 'a' * 40
        pr = {'number': 24, 'url': 'https://github.com/example/repo/pull/24', 'state': 'OPEN', 'isDraft': False,
              'baseRefName': 'main', 'baseRef': {'target': {'oid': 'c'*40}}, 'headRefName': 'topic', 'headRefOid': head, 'mergeStateStatus': 'CLEAN',
              'reviewDecision': None, 'repository': {'id': 'R_local'},
              'commits': {'nodes': [{'commit': {'oid': head, 'statusCheckRollup': {'state': 'SUCCESS'}}}]},
              'reviewThreads': {'nodes': [{'isResolved': False, 'isOutdated': True}], 'pageInfo': {'hasNextPage': False}}}
        config = {'githubOwner': 'example', 'githubRepo': 'repo'}
        def fetch(url, hosts, headers, payload=None):
            if payload:
                request = json.loads(payload)
                if request['query'] == context.CHECK_DIAGNOSTICS:
                    self.assertEqual(request['variables'], {'owner': 'example', 'repo': 'repo', 'head': head})
                    run = {'name': 'build', 'conclusion': 'FAILURE', 'detailsUrl': 'https://github.com/example/repo/actions/runs/46409083322/job/141814949812',
                           'annotations': {'nodes': [{'annotationLevel': 'FAILURE', 'path': 'src/app.cs', 'message': 'error CS0579'}],
                                           'pageInfo': {'hasNextPage': False}}}
                    contexts = {'nodes': [run, {'name': 'lint', 'conclusion': 'SUCCESS'}], 'pageInfo': {'hasNextPage': False}}
                    data = {'data': {'repository': {'object': {'oid': head, 'statusCheckRollup': {'contexts': contexts}}}}}
                    return url, 'application/json', json.dumps(data).encode()
                self.assertEqual(request['variables'], {'owner': 'example', 'repo': 'repo', 'number': 24})
                self.assertEqual(url, 'https://api.github.com/graphql')
                self.assertIn(request['query'], (context.ISSUE_PROGRESS, context.PULL_PROGRESS))
                links = {'nodes': [pr, {**pr, 'repository': {'id': 'R_other'}, 'number': 42}], 'pageInfo': {'hasNextPage': False}}
                data = {'data': {'repository': {'id': 'R_local', 'pullRequest': pr, 'issue': {'closedByPullRequestsReferences': links}}}}
            elif '?' in url:
                data = []
            else:
                data = {'number': 24, 'labels': [], 'head': {'sha': head}, 'base': {'sha': 'b'*40}, 'merged': False}
            return url, 'application/json', json.dumps(data).encode()

        with patch.object(context, 'fetch', side_effect=fetch):
            linked = context.github_context('github_issue', 24, config, 'fixture')['linkedPullRequests']
            self.assertEqual([item['number'] for item in linked], [24])
            current = context.github_context('github_pull_request', 24, config, 'fixture')
            self.assertEqual(current['progress']['checksState'], 'SUCCESS')
            self.assertEqual(current['baseSha'], 'c'*40)
            self.assertEqual(current['reviewThreads']['unresolvedOnCurrentDiff'], 0)
            self.assertEqual(current['reviewThreads']['unresolved'], 1)
            pr['commits']['nodes'][0]['commit']['statusCheckRollup']['state'] = 'FAILURE'
            diagnostics = context.github_context('github_pull_request', 24, config, 'fixture')
            self.assertEqual(diagnostics['checkLogs'], {'tool': 'github_check_logs', 'number': 24, 'headSha': head})
            failed = diagnostics['failedChecks']
            self.assertEqual([item['name'] for item in failed], ['build'])
            self.assertEqual((failed[0]['runId'], failed[0]['jobId']), (46409083322, 141814949812))
            self.assertEqual(failed[0]['annotations'][0]['message'], 'error CS0579')
            pr['commits']['nodes'][0]['commit']['oid'] = 'c'*40
            self.assertIsNone(context.github_context('github_pull_request', 24, config, 'fixture')['progress']['checksState'])
            pr['headRefOid'] = 'c'*40
            changed = context.github_context('github_pull_request', 24, config, 'fixture')
            self.assertTrue(changed['progressUnavailable'])
            self.assertNotIn('progress', changed)


if __name__ == "__main__":
    unittest.main()
