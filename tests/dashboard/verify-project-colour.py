"""Exercise all ten project palettes against a real Symphony host."""
import asyncio
from importlib import import_module
import shutil

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host


async def verify(base):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
        await page.goto(base)
        appearance = await (await page.request.get(base + "/api/v1/appearance")).json()
        dialog = page.get_by_role("dialog", name="Project colour")
        trigger = page.get_by_role("button", name="Project colour", exact=True)
        colour_meta = page.locator('meta[name="theme-color"]')
        await expect(page.locator("#health")).to_have_text("Healthy")
        healthy = await page.locator("#health").evaluate("(el) => getComputedStyle(el).backgroundColor")
        await trigger.click()
        radios = dialog.get_by_role("radio")
        await expect(radios).to_have_count(10)
        await expect(dialog.get_by_role("radio", name="Forest")).to_be_focused()
        await page.keyboard.press("ArrowRight")
        await expect(dialog.get_by_role("radio", name="Teal")).to_be_checked()

        rails = set()
        for colour in appearance["colours"]:
            await dialog.locator("label").filter(has_text=colour["name"]).click()
            await expect(dialog.get_by_role("radio", name=colour["name"], exact=True)).to_be_checked()
            await expect(colour_meta).to_have_attribute("content", colour["hex"])
            rails.add(await page.locator(".dashboard-rail").evaluate("(el) => getComputedStyle(el).backgroundImage"))
            assert await page.locator("#health").evaluate("(el) => getComputedStyle(el).backgroundColor") == healthy
            contrast = await page.evaluate("""() => {
                const sample = document.createElement("span"), canvas = document.createElement("canvas");
                const ctx = canvas.getContext("2d");
                document.body.append(sample);
                function luminance(token) {
                    sample.style.color = 'var(' + token + ')';
                    ctx.fillStyle = getComputedStyle(sample).color;
                    ctx.fillRect(0, 0, 1, 1);
                    const rgb = Array.from(ctx.getImageData(0, 0, 1, 1).data).slice(0, 3).map(byte => {
                        const n = byte / 255;
                        return n <= 0.04045 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4;
                    });
                    return rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
                }
                const pairs = [['--ink','--canvas'], ['--muted','--surface'], ['--accent','--soft'],
                    ['--on-rail-muted','--rail-raised'], ['--on-rail','--rail']];
                const ratios = pairs.map(pair => {
                    const [a,b] = pair.map(luminance);
                    return (Math.max(a,b) + 0.05) / (Math.min(a,b) + 0.05);
                });
                sample.remove();
                return Math.min(...ratios);
            }""")
            assert contrast >= 4.5, (colour["name"], contrast)
        assert len(rails) == 10
        await page.keyboard.press("Escape")
        await expect(dialog).not_to_be_visible()
        await expect(trigger).to_be_focused()
        await expect(colour_meta).to_have_attribute("content", appearance["colours"][0]["hex"])
        unchanged = await (await page.request.get(base + "/api/v1/appearance")).json()
        assert unchanged["primaryColour"] == "forest"

        await trigger.click()
        await dialog.locator("label").filter(has_text="Cobalt").click()
        await dialog.get_by_role("button", name="Save colour").click()
        await expect(dialog).not_to_be_visible()
        await expect(page.locator("#colour-announcement")).to_have_text("Cobalt saved for fixture/dispatch.")
        cobalt = next(c["hex"] for c in appearance["colours"] if c["id"] == "cobalt")
        await page.reload()
        await expect(colour_meta).to_have_attribute("content", cobalt)

        phone = await browser.new_page(viewport={"width": 320, "height": 640}, reduced_motion="reduce")
        await phone.goto(base + "/#config")
        await expect(phone.locator('meta[name="theme-color"]')).to_have_attribute("content", cobalt)
        await phone.locator("#view-config").get_by_role("button", name="Project colour").click()
        mobile_dialog = phone.get_by_role("dialog", name="Project colour")
        await expect(mobile_dialog.get_by_role("radio", name="Cobalt")).to_be_checked()
        bounds = await mobile_dialog.bounding_box()
        assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 320
        assert await mobile_dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        # An operator in another browser saves while the mobile preview is still open.
        external = await page.request.put(base + "/api/v1/appearance", data={
            "projectId": appearance["projectId"], "expectedColour": "cobalt", "primaryColour": "amber"})
        assert external.ok
        await mobile_dialog.locator("label").filter(has_text="Plum").click()
        await mobile_dialog.get_by_role("button", name="Save colour").click()
        await expect(mobile_dialog.get_by_role("status")).to_contain_text("Another operator changed")
        await expect(mobile_dialog.get_by_role("radio", name="Amber")).to_be_checked()
        await mobile_dialog.get_by_role("button", name="Cancel").click()
        confirmed = await (await page.request.get(base + "/api/v1/appearance")).json()
        assert confirmed["primaryColour"] == "amber"
        await browser.close()


if __name__ == "__main__":
    with host() as base_url:
        asyncio.run(verify(base_url))
