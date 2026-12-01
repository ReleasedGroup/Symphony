"""Exercise the catalog draft and save controls with the Marketplace path validator."""
import asyncio
from importlib import import_module
import json
from pathlib import Path
import shutil
import sys

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/container"))
from workspace_config import validate_catalog


async def verify(base):
    saved = {"mcpServers": {}, "webHosts": ["docs.example.com"]}
    workflow = ".github/workflows/cd-release.yml"

    async def catalog_api(route):
        nonlocal saved
        path = route.request.url.removeprefix(base + "/api/v1/config")
        if path == "":
            return await route.fulfill(json=["tools"])
        if route.request.method != "GET":
            candidate = json.loads(route.request.post_data_json["text"])
            try:
                validate_catalog(candidate)
            except ValueError as error:
                return await route.fulfill(status=400, json={"error": {"message": str(error)}})
            if path == "/tools/validate":
                return await route.fulfill(json={"valid": True})
            saved = candidate
        await route.fulfill(json={"text": json.dumps(saved, indent=2), "revision": "catalog-revision", "managed": True})

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 390, "height": 844})
        await page.route("**/api/v1/config", catalog_api)
        await page.route("**/api/v1/config/tools**", catalog_api)
        await page.goto(base + "/#config/tools")
        source = page.locator("#config-source")
        draft = {**saved, "webHosts": ["docs.example.com", "learn.microsoft.com"]}
        await source.fill(json.dumps(draft))
        open_dialog = page.get_by_role("button", name="Trusted workflows")
        await open_dialog.click()
        dialog = page.get_by_role("dialog", name="Trusted workflows")
        paths = dialog.get_by_label("Workflow paths")
        apply = dialog.get_by_role("button", name="Apply to draft")
        await expect(paths).to_be_focused()
        await paths.fill(".github/workflows/*.yml")
        await apply.click()
        await expect(dialog.get_by_role("status")).to_contain_text("distinct, exact")
        assert json.loads(await source.input_value()) == draft
        await paths.fill(workflow)
        await apply.click()
        await expect(dialog).to_have_count(0)
        assert saved["webHosts"] == ["docs.example.com"] and "trustedWorkflowPaths" not in saved
        assert json.loads(await source.input_value()) == {**draft, "trustedWorkflowPaths": [workflow]}
        await page.get_by_role("button", name="Save changes").click()
        await expect(page.locator("#edit-state")).to_have_text("Saved")
        assert saved["trustedWorkflowPaths"] == [workflow] and saved["webHosts"] == draft["webHosts"]
        await open_dialog.click()
        await expect(paths).to_have_value(workflow)
        await paths.fill("")
        await page.keyboard.press("Escape")
        await expect(dialog).to_have_count(0)
        await open_dialog.click()
        await expect(paths).to_have_value(workflow)
        await paths.fill("")
        await apply.click()
        await page.get_by_role("button", name="Save changes").click()
        await expect(page.locator("#edit-state")).to_have_text("Saved")
        assert saved["trustedWorkflowPaths"] == []
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await browser.close()


if __name__ == "__main__":
    with host() as url:
        asyncio.run(verify(url))
