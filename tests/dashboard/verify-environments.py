"""Exercise image configuration, concurrent edits and Cloud task receipts in the dashboard."""
import asyncio
from importlib import import_module
import json
from pathlib import Path
import shutil
import sys
import tempfile

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/container"))
import cloud_tasks
from workspace_config import validate_catalog


async def verify(base, private_home):
    saved = {"mcpServers": {}, "webHosts": ["docs.example.com"]}
    revision, signed_in, submissions = 1, False, []
    url = "https://chatgpt.com/codex/tasks/task_fixture"

    def invoke(home, args, prompt=None):
        assert home == private_home
        if not signed_in:
            raise ValueError("Connect a ChatGPT account under Codex settings to use Codex Cloud.")
        if args[0] == "list":
            return json.dumps({"tasks": [{"url": url, "title": "Unit tests", "status": "ready"}] if submissions else []}), False
        assert args == ["exec", "--env", "env_" + "a"*70, "--branch", "develop", "-"]
        submissions.append(prompt)
        return url, False

    async def api(route):
        nonlocal saved, revision
        if route.request.url.endswith("/tools"):
            if route.request.method == "PUT":
                body = route.request.post_data_json
                if body["expectedRevision"] != str(revision):
                    return await route.fulfill(status=409, json={"error": {"message": "The file changed. Reload its latest revision."}})
                try:
                    saved = validate_catalog(json.loads(body["text"]))
                except ValueError as error:
                    return await route.fulfill(status=400, json={"error": {"message": str(error)}})
                revision += 1
            return await route.fulfill(json={"text": json.dumps(saved), "revision": str(revision), "managed": True})
        action = "list" if route.request.method == "GET" else "submit"
        body = {"target": "hosted", "action": action, **(route.request.post_data_json or {})}
        try:
            result = cloud_tasks.operate(body, catalog=saved, home=private_home, invoke=invoke)
        except ValueError as error:
            return await route.fulfill(status=400, json={"error": {"message": str(error)}})
        return await route.fulfill(json=result)

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.route("**/api/v1/config/tools", api)
        await page.route("**/api/v1/config/cloud/hosted/tasks", api)
        await page.goto(base + "/#environments")
        view = page.locator("#view-environments")
        await expect(view.get_by_text("No development images configured.")).to_be_visible()
        await view.get_by_role("button", name="Add image").click()
        dialog = page.get_by_role("dialog")
        await dialog.get_by_label("Start with").select_option("python")
        await dialog.get_by_label("Working directory").fill("services/api")
        await dialog.get_by_role("button", name="Save image").click()
        await expect(view.get_by_text("Python saved.")).to_be_visible()
        await expect(view.get_by_text("Default", exact=True)).to_be_visible()
        images = saved["developmentEnvironments"]["images"]
        assert images[0]["checks"][0]["directory"] == "services/api"

        await view.get_by_role("button", name="Add image").click()
        await dialog.get_by_label("Start with").select_option("custom")
        await dialog.get_by_label("Display name").fill("Package tools")
        tag = "registry.example:5000/tools/build@sha256:" + "a"*64
        await dialog.get_by_label("Container image").fill(tag)
        await dialog.get_by_label("Check name").fill("Packaging")
        await dialog.get_by_label("Command", exact=True).fill("./scripts/package")
        saved["webHosts"].append("new.example.com")
        revision += 1
        await dialog.get_by_role("button", name="Save image").click()
        await expect(dialog.get_by_role("status")).to_contain_text("file changed")
        await dialog.get_by_role("button", name="Reload saved settings").click()
        await expect(dialog.get_by_role("status")).to_contain_text("Latest settings loaded")
        await expect(dialog.get_by_label("Container image")).to_have_value(tag)
        await dialog.get_by_role("button", name="Save image").click()
        await expect(view.get_by_text("Package tools saved.")).to_be_visible()
        assert saved["webHosts"] == ["docs.example.com", "new.example.com"]
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await view.get_by_role("button", name="Connect environment").click()
        await dialog.get_by_label("Display name").fill("Hosted")
        await dialog.get_by_label("Published environment ID or unique name").fill("env_" + "a"*70)
        await dialog.get_by_label("Remote Git branch").fill("develop")
        await expect(dialog.get_by_label("Allow issue workers")).not_to_be_checked()
        await dialog.get_by_role("button", name="Save connection").click()
        await expect(view.get_by_text("Hosted saved.")).to_be_visible()
        await view.get_by_role("button", name="View tasks").click()
        await expect(dialog.get_by_text("Connect a ChatGPT", exact=False)).to_be_visible()
        signed_in = True
        await dialog.get_by_role("button", name="Refresh").click()
        await expect(dialog.get_by_text("No recent tasks in this environment.")).to_be_visible()
        await dialog.get_by_label("New task").fill("Run the unit tests")
        await dialog.get_by_role("button", name="Send task").click()
        await expect(dialog.get_by_role("link", name="Open in Codex")).to_have_attribute("href", url)
        await expect(dialog.get_by_role("link", name="Unit tests")).to_be_visible()
        assert submissions == ["Run the unit tests"]
        await page.keyboard.press("Escape")
        await expect(view.get_by_role("button", name="View tasks")).to_be_focused()

        row = view.get_by_role("listitem").filter(has_text="Package tools")
        await row.get_by_role("button", name="Edit").click()
        await dialog.get_by_label("Use as the default image").check()
        await dialog.get_by_role("button", name="Save image").click()
        await expect(row.get_by_text("Default", exact=True)).to_be_visible()
        await row.get_by_role("button", name="Remove").click()
        await dialog.get_by_role("button", name="Cancel").click()
        await expect(row).to_be_visible()
        await row.get_by_role("button", name="Remove").click()
        await dialog.get_by_role("button", name="Remove", exact=True).click()
        await expect(view.get_by_text("Package tools removed.")).to_be_visible()
        assert saved["developmentEnvironments"]["default"] is None
        assert len(saved["developmentEnvironments"]["images"]) == len(saved["developmentEnvironments"]["cloud"]) == 1
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await browser.close()


if __name__ == "__main__":
    with host() as base, tempfile.TemporaryDirectory() as directory:
        asyncio.run(verify(base, Path(directory)))
