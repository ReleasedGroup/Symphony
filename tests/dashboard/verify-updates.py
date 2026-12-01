"""Exercise the Marketplace update channel and maintenance window against a disposable host."""
import asyncio
from importlib import import_module
import json
from pathlib import Path
import shutil
import tempfile
from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host


async def verify(base, directory=None):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.goto(base + "/#instance")
        await page.get_by_role("link", name="Updates", exact=True).click()
        await expect(page.get_by_role("heading", name="Release status")).to_be_visible()
        if directory is None:
            await expect(page.get_by_text("Self-managed", exact=True)).to_be_visible()
            await expect(page.locator("#updates-policy")).to_be_hidden()
            await browser.close()
            return
        status = page.locator("#updates-status")
        channel = page.get_by_label("Release channel")
        start = page.get_by_label("Window start (UTC)")
        duration = page.get_by_label("Window length")
        save = page.get_by_role("button", name="Save settings", exact=True)
        reload = page.get_by_role("button", name="Reload settings")
        feedback = page.locator("#updates-feedback")
        await expect(status).to_contain_text("v1.0.2")
        await expect(channel).to_have_value("manual")
        await expect(start).to_be_hidden()
        await expect(save).to_be_disabled()
        await channel.select_option("latest")
        await start.fill("23:30")
        await duration.select_option("240")
        await save.click()
        await expect(feedback).to_have_text("Update settings saved.")
        await expect(status).to_contain_text("(your time)")
        await page.reload()
        await expect(channel).to_have_value("latest")
        await expect(start).to_have_value("23:30")
        await expect(duration).to_have_value("240")
        # A second operator wins the update while the first has an unsaved edit.
        await channel.select_option("patch")
        api = base + "/api/v1/updates"
        snapshot = await (await page.request.get(api)).json()
        payload = {"expectedRevision": snapshot["revision"], "policy": dict(snapshot["policy"], startUtc="03:15")}
        assert (await page.request.put(api, headers={"Origin": "https://other.invalid"}, data=payload)).status == 403
        assert (await page.request.put(api, data=dict(payload, policy=dict(payload["policy"], channel="custom")))).status == 400
        assert (await page.request.put(api, data=payload)).status == 200
        await page.get_by_role("button", name="Refresh", exact=True).click()
        await expect(channel).to_have_value("patch")
        await save.click()
        await expect(feedback).to_contain_text("Another operator changed")
        await expect(channel).to_have_value("patch")
        await reload.click()
        await expect(channel).to_have_value("latest")
        await expect(start).to_have_value("03:15")
        await page.set_viewport_size({"width": 320, "height": 780})
        await channel.select_option("patch")
        await save.focus()
        await page.keyboard.press("Enter")
        await expect(feedback).to_have_text("Update settings saved.")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await channel.select_option("manual")
        await save.click()
        await expect(start).to_be_hidden()
        assert (await (await page.request.get(api)).json())["policy"]["channel"] == "manual"

        # A replacement engine may resume only when the host's read-only status mount is accessible and clear.
        public = directory / "public"
        hold = public / "switch-in-progress"
        assert (await page.request.post(base + "/api/v1/management/pause")).ok
        hold.touch()
        assert (await page.request.post(base + "/api/v1/management/resume")).status == 409
        hold.unlink()
        public.rename(directory / "offline-status")
        assert (await page.request.post(base + "/api/v1/management/resume")).status == 503
        (directory / "offline-status").rename(public)
        assert (await page.request.post(base + "/api/v1/management/resume")).ok
        await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "preferences").mkdir()
        (root / "public").mkdir()
        (root / "preferences/policy.json").write_text(json.dumps({"channel": "manual", "startUtc": "02:00", "durationMinutes": 120}))
        (root / "public/status.json").write_text(json.dumps({"phase": "available", "availableVersion": "v1.0.2",
                                                           "lastCheckedAt": "2026-10-14T13:02:00+00:00"}))
        with host({"MarketplaceUpdates__Directory": tmp}) as url:
            asyncio.run(verify(url, root))
    with host() as url:
        asyncio.run(verify(url))
