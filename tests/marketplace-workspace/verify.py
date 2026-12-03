"""Exercise actual Codex MCP calls in a disposable, assigned Git worktree."""
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import tomllib


@contextmanager
def session():
    proc = subprocess.Popen(["/opt/symphony/marketplace-codex", "app-server"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    identifier = 0
    def rpc(method, params):
        nonlocal identifier
        identifier += 1
        proc.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        for line in proc.stdout:
            reply = json.loads(line)
            if reply.get("id") == identifier:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply["result"]
        raise RuntimeError("Codex closed its protocol stream.")
    try:
        rpc("initialize", {"clientInfo":{"name":"symphony-worker-verification","version":"1"},
                           "capabilities":{"experimentalApi":True}})
        proc.stdin.write('{"method":"initialized","params":{}}\n')
        proc.stdin.flush()
        if "--check-instance" in sys.argv:
            saved = tomllib.loads(Path(os.environ["CODEX_HOME"], "config.toml").read_text())
            effective = rpc("config/read", {"includeLayers": False})["config"]
            assert effective["model"] == saved["model"]
            assert effective["model_reasoning_effort"] == saved["model_reasoning_effort"]
            assert effective["mcp_servers"]["symphony_workspace"]["tool_timeout_sec"] == 980
            assert effective["mcp_servers"]["fixture_docs"]["enabled"] is False
            assert effective["projects"][os.getcwd()]["trust_level"] == "untrusted"
        thread = rpc("thread/start", {"cwd":os.getcwd(), "ephemeral":True, "sandbox":"workspace-write", "approvalPolicy":"never"})
        if "--check-instance" in sys.argv:
            assert thread["model"] == saved["model"] and thread["reasoningEffort"] == saved["model_reasoning_effort"]
        def tool(name, args, *, server="symphony_workspace", reject=False):
            result = rpc("mcpServer/tool/call", {"threadId":thread["thread"]["id"], "server":server, "tool":name, "arguments":args})
            if bool(result.get("isError")) != reject:
                raise RuntimeError(f"{server}.{name}: {result['content']}")
            if reject:
                return
            text = result["content"][0].get("text", "")
            return json.loads(text) if server == "symphony_workspace" else text
        yield tool
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def verify(live):
    git_pointer = Path(".git").read_bytes()
    with session() as tool:
        if "--check-instance" in sys.argv:
            previous = tool("read_file", {"path": "diff-check.txt"})
            bad = tool("write_file", {"path": "diff-check.txt", "text": "trailing  \n", "expectedRevision": previous["revision"]})
            check = tool("run_check", {"check": "git_diff_check"})
            assert check["exitCode"] == 2 and "diff-check.txt:1: trailing whitespace" in check["output"], check
            tool("write_file", {"path": "diff-check.txt", "text": previous["text"], "expectedRevision": bad["revision"]})
            assert tool("run_check", {"check": "git_diff_check"})["exitCode"] == 0
        edit = {"path":"proof.txt","text":"saved\n","expectedRevision":None}
        revision = tool("write_file", edit)["revision"]
        data = tool("read_file", {"path":"proof.txt"})
        assert data == {"text":"saved\n","revision":revision}
        tool("write_file", edit, reject=True)
        for path in ("../sibling/proof.txt", ".git", ".codex/config.toml"):
            tool("write_file", {**edit, "path":path}, reject=True)
        assert Path(".git").read_bytes() == git_pointer
        binary = {"path":"proof.bin","encoding":"base64","text":"AP8K","expectedRevision":None}
        tool("write_file", binary)
        assert tool("read_file", {"path":"proof.bin","encoding":"base64"})["text"] == "AP8K"
        check_source = """const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
test('isolated check', () => {
  assert.equal(fs.readFileSync('proof.txt', 'utf8'), 'saved\\n');
  assert.throws(() => fs.writeFileSync('/work/proof.txt', 'unexpected'));
  assert.equal(fs.existsSync('/var/lib/symphony/workspaces/worktrees/sibling/proof.txt'), false);
  assert.equal(fs.existsSync('/var/run/docker.sock'), false);
  for (const key of ['OPENAI_API_KEY','GITHUB_TOKEN','MARKETPLACE_LEASE_KEY'])
    assert.equal(process.env[key], undefined);
  assert.deepEqual(Object.keys(os.networkInterfaces()).filter(name => name !== 'lo'), []);
});
"""
        tool("write_file", {"path":"proof.test.js","text":check_source,"expectedRevision":None})
        check = tool("run_check", {"check":"node_test"})
        if check["exitCode"] or "isolated check" not in check["output"]:
            raise RuntimeError(f"Offline repository check failed: {check}")
        assert Path("proof.txt").read_text() == "saved\n"
        if live or "--check-nuget" in sys.argv:
            project = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net10.0</TargetFramework><IsTestProject>true</IsTestProject></PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.14.1" />
    <PackageReference Include="xunit" Version="2.9.3" />
    <PackageReference Include="xunit.runner.visualstudio" Version="3.1.4" />
  </ItemGroup>
</Project>"""
            test = """using System;
using System.IO;
using System.Linq;
using System.Net.NetworkInformation;
using Xunit;
public class RestoredPackageTest {
    [Fact] public void TestProcessIsIsolated() {
        Assert.All(NetworkInterface.GetAllNetworkInterfaces(), nic => Assert.Equal(NetworkInterfaceType.Loopback, nic.NetworkInterfaceType));
        Assert.False(File.Exists("/run/symphony-nuget.sock"));
        Assert.False(File.Exists("/work/proof.txt"));
        Assert.Null(Environment.GetEnvironmentVariable("GITHUB_TOKEN"));
        Assert.True(Directory.Exists(Path.Combine(Environment.GetEnvironmentVariable("NUGET_PACKAGES"), "xunit", "2.9.3")));
    }
}"""
            for file, content in (("Proof.csproj", project), ("Proof.cs", test)):
                tool("write_file", {"path":file, "text":content, "expectedRevision": None})
            checked = tool("run_check", {"check":"dotnet_test", "target":"Proof.csproj"})
            if checked["exitCode"] or checked["phase"] != "test" or not re.search(r"\bPassed:\s*1\b", checked["output"]):
                raise RuntimeError(f"Cold NuGet restore and .NET test failed: {checked}")
            assert not Path("bin").exists() and not Path("obj").exists()
            print("Cold public NuGet restore and one offline .NET test passed.")
        if "--check-playwright" in sys.argv:
            package = {"name": "browser-proof", "version": "1.0.0", "dependencies": {"is-number": "7.0.0"}}
            dependency = {"version": "7.0.0", "resolved": "https://registry.npmjs.org/is-number/-/is-number-7.0.0.tgz",
                          "integrity": "sha512-41Cifkg6e8TylSpdtTpeLVMqvSBEVzTttHvERD741+pnZ8ANv0004MRL43QKPDlK9cGvNp6NZWZUBlbGXYxxng=="}
            lock = {"name": package["name"], "version": package["version"], "lockfileVersion": 3,
                    "packages": {"": package, "node_modules/is-number": dependency}}
            for name, content in (("package.json", json.dumps(package)), ("package-lock.json", json.dumps(lock)),
                                  ("browser-proof.test.cjs", Path("/opt/browser-proof.test.cjs").read_text())):
                tool("write_file", {"path": name, "text": content, "expectedRevision": None})
            checked = tool("run_check", {"check": "playwright_test", "target": "browser-proof.test.cjs", "npmProject": "."})
            if checked["exitCode"] or checked["phase"] != "test" or not re.search(r"\bpass 7\b", checked["output"]):
                raise RuntimeError(f"Isolated Playwright browser matrix failed: {checked}")
            for name, content in (("playwright.config.cjs", "module.exports = { testMatch: 'config-proof.spec.mjs' };"),
                                  ("config-proof.spec.mjs", "import {test,expect} from '@playwright/test'; "
                                   "test('configured browser', async ({page}) => {await page.setContent('<h1>Ready</h1>'); "
                                   "await expect(page.getByRole('heading')).toHaveText('Ready');});")):
                tool("write_file", {"path": name, "text": content, "expectedRevision": None})
            configured = tool("run_check", {"check": "playwright_test", "target": "playwright.config.cjs"})
            if configured["exitCode"] or "1 passed" not in configured["output"]:
                raise RuntimeError(f"Playwright Test configuration failed: {configured}")
            assert not Path("node_modules").exists() and not Path("test-results").exists()
            print("Playwright passed seven desktop/mobile profiles and a configured ESM suite.")
        installed = tool("list_tool_catalog", {})
        assert "openai_docs" in installed["mcpServers"]
        current = tool("read_tool_config", {})
        tool("save_tool_config", {"expectedRevision":current["revision"],"text":'sandbox_mode="invalid"'}, reject=True)
        changed = 'web_search="live"\n'
        if live:
            changed += '[mcp_servers.openai_docs]\nurl="https://developers.openai.com/mcp"\nenabled_tools=["fetch_openai_doc"]\n'
        saved = tool("save_tool_config", {"expectedRevision":current["revision"],"text":changed})
        tool("save_tool_config", {"expectedRevision":current["revision"],"text":changed}, reject=True)
    with session() as tool:
        assert tool("read_tool_config", {}) == saved
        assert tool("read_file", {"path":"proof.txt"})["text"] == "saved\n"
        if live:
            issue = tool("github_issue", {"number":106})
            assert issue["number"] == 106 and issue["html_url"] == "https://github.com/ReleasedGroup/Symphony/issues/106"
            pr = tool("github_pull_request", {"number":107})
            assert pr["number"] == 107 and pr["html_url"] == "https://github.com/ReleasedGroup/Symphony/pull/107"
            url = "https://raw.githubusercontent.com/ReleasedGroup/Symphony/main/README.md"
            assert "Symphony" in tool("read_web", {"url":url})["text"]
            tool("read_web", {"url":"http://169.254.169.254/"}, reject=True)
            docs = tool("fetch_openai_doc", {"url":"https://developers.openai.com/codex/concepts/sandboxing"}, server="openai_docs")
            assert len(docs) > 500 and "sandbox" in docs[:1000].lower()
            print("Live GitHub issue and PR, public web page and newly enabled documentation MCP passed.")
    print("Worktree edits, metadata and sibling denial, offline check isolation and config.toml persistence passed.")


def verify_failed_job(number, job_id, diagnostic):
    """Read-only integration profile for a retained Actions log in the configured repository."""
    with session() as tool:
        pr = tool("github_pull_request", {"number": number})
        revision = {"number": number, "headSha": pr["headSha"]}
        report = tool("github_check_logs", {**revision, "jobId": job_id})
        assert report["headSha"] == pr["headSha"] and report["jobId"] == job_id
        assert report["failedSteps"] and diagnostic in report["log"], "Expected diagnostic missing from failed step"
        page = tool("github_check_logs", {**revision, "jobId": job_id, "offset": 0})
        assert page["view"] == "page" and page["offset"] == 0 and page["log"]
        print(f"Codex read {report['workflow']} / {report['name']} on PR #{number} at {pr['headSha']}.")
        print("Failed steps:", ", ".join(step["name"] for step in report["failedSteps"]))


if __name__ == "__main__":
    def timed_out(_signal, _frame):
        raise TimeoutError("Workspace integration timed out.")
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(1100)
    if sys.argv[1:2] == ["--check-github-job"]:
        _, _, number, job_id, diagnostic = sys.argv
        verify_failed_job(int(number), int(job_id), diagnostic)
    else:
        verify(sys.argv[1:] == ["--live-context"])
