"""Exercise the published dashboard controls against a disposable Symphony host."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.request import urlopen

from playwright.async_api import async_playwright, expect


@contextmanager
def host(extra_env=None, *, database_path=None, tracker_endpoint="http://127.0.0.1:1/graphql"):
    repo = Path(__file__).resolve().parents[2]
    dll = repo / "src/Symphony.Host/bin/Release/net10.0/Symphony.dll"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        workflow = root / "WORKFLOW.md"
        workflow.write_text(f"""---
tracker:
  kind: github
  endpoint: {tracker_endpoint}
  api_key: disposable
  owner: fixture
  repo: dispatch
workspace:
  root: ./workspaces
---
Disposable dashboard test.
""")
        env = {**os.environ, "CODEX_HOME": str(root / "codex"), **(extra_env or {}), "ManagedLease__Enabled": "false",
               "Persistence__ConnectionString": f"Data Source={database_path or root / 'test.db'}"}
        with (root / "host.log").open("w+") as log:
            proc = subprocess.Popen(["dotnet", str(dll), str(workflow), "--port", str(port)],
                                    cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                for _ in range(100):
                    try:
                        with urlopen(base + "/api/v1/health", timeout=1):
                            break
                    except OSError:
                        if proc.poll() is not None:
                            log.seek(0)
                            raise RuntimeError(log.read())
                        time.sleep(.1)
                else:
                    raise TimeoutError("Dashboard host did not become healthy.")
                yield base
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


async def verify(base):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.goto(base)
        pause = page.get_by_role("button", name="Pause Symphony")
        resume = page.get_by_role("button", name="Resume Symphony")
        message = page.locator("#dispatch-message")
        await expect(pause).to_be_enabled()
        await expect(resume).to_be_disabled()

        # Hold a pre-pause status response until the real pause POST has completed.
        started, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_read(route):
            old = await route.fetch()
            started.set()
            await release.wait()
            await route.fulfill(response=old)
            delivered.set()

        status_path = "**/api/v1/management/status"
        await page.route(status_path, slow_read)
        await page.get_by_role("button", name="Refresh", exact=True).click()
        await asyncio.wait_for(started.wait(), timeout=10)
        await pause.click()
        await expect(resume).to_be_enabled()
        release.set()
        await asyncio.wait_for(delivered.wait(), timeout=10)
        await page.wait_for_load_state("networkidle")
        await expect(pause).to_be_disabled()
        await expect(message).to_contain_text("Dispatch paused.")
        await page.unroute(status_path, slow_read)

        # A fresh mobile page reads the persisted pause and exposes the same controls.
        await page.set_viewport_size({"width": 320, "height": 780})
        drawer = page.get_by_role("button", name="Log drawer", exact=True)
        await drawer.click()
        await expect(resume).to_be_enabled()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await drawer.click()
        await page.goto(base + "/#logs")
        await page.reload()
        await expect(resume).to_be_enabled()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await resume.focus()
        await page.keyboard.press("Enter")
        await expect(pause).to_be_enabled()
        with urlopen(base + "/api/v1/management/status") as response:
            assert json.load(response)["paused"] is False

        # Drop the response after the host has committed the pause.
        async def lost_response(route):
            assert (await route.fetch()).ok
            await route.abort("failed")

        await page.route("**/api/v1/management/pause", lost_response)
        await pause.click()
        await expect(message).to_contain_text("Dispatch paused.")
        await expect(resume).to_be_enabled()
        await browser.close()


if __name__ == "__main__":
    with host() as base_url:
        asyncio.run(verify(base_url))
