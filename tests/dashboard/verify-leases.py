"""Exercise the coordination lease panel against a disposable host and SQLite journal."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import NAMESPACE_URL, uuid5

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
OWNER = "symphony-preview.australiaeast.cloudapp.azure.com"
REMOTE = "remote-" + "a" * 50 + "." + "b" * 60 + ".australiaeast.cloudapp.azure.com"
CUSTOM = "external-" + "x" * 132 + "<archive>"


def run_id(number):
    return uuid5(NAMESPACE_URL, f"fixture/run/{number}").hex


def worker_name(number):
    attempt_id = uuid5(NAMESPACE_URL, f"fixture/attempt/{number}").hex
    return f"worker:{run_id(number)}:{attempt_id}"


def seed(db):
    now = datetime.now(timezone.utc)

    def timestamp(seconds):
        return (now + timedelta(seconds=seconds)).isoformat(sep=" ")

    leases = [("poll-dispatch", OWNER, timestamp(-120), timestamp(-40), timestamp(-40))]
    for number in range(35, 40):
        db.execute("""INSERT INTO runs
            (Id, IssueId, IssueIdentifier, OwnerInstanceId, Status, State, StartedAtUtc,
             CleanupWorkspaceOnStop, TurnCount, InputTokens, OutputTokens, TotalTokens,
             LastReportedInputTokens, LastReportedOutputTokens, LastReportedTotalTokens)
            VALUES (?, ?, ?, ?, 'running', 'Open', ?, 0, 0, 0, 0, 0, 0, 0, 0)""",
                   (run_id(number), f"issue-{number}", f"#{number}", OWNER, timestamp(-120)))
        leases.append((worker_name(number), OWNER, timestamp(-120), timestamp(-5), timestamp(895)))
    leases.extend([
        ("cleanup-review:issue-39", OWNER, timestamp(-90), timestamp(-8), timestamp(892)),
        (worker_name(50), REMOTE, timestamp(-120), timestamp(-45), timestamp(-30)),
        (CUSTOM, REMOTE, timestamp(-120), timestamp(-9), timestamp(891)),
    ])
    db.executemany("""INSERT OR REPLACE INTO instance_leases
        (LeaseName,OwnerInstanceId,AcquiredAtUtc,UpdatedAtUtc,ExpiresAtUtc) VALUES (?,?,?,?,?)""", leases)
    db.commit()


async def verify(base, db):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(reduced_motion="reduce")
        await page.clock.install()
        await page.goto(base + "/#instance")
        panel = page.locator("#instance-leases")
        rows = panel.locator("details")
        worker = panel.locator(f'details[data-lease="{worker_name(37)}"]')
        summary = worker.locator("summary")
        await expect(rows).to_have_count(9)
        await expect(summary).to_contain_text("Worker #37")
        await expect(summary).to_contain_text("This instance")
        await expect(summary).to_contain_text("Active")
        await expect(rows.first.locator(".lease-title")).to_have_text("Issue dispatch")
        await expect(panel.locator('[data-lease^="worker:"] .lease-ref').filter(has_text="#")).to_have_text(
            ["#35", "#36", "#37", "#38", "#39"])
        await expect(panel.locator('[data-lease="cleanup-review:issue-39"] summary')).to_contain_text("Cleanup review #39")
        unknown_worker = panel.locator(f'details[data-lease="{worker_name(50)}"] summary')
        await expect(unknown_worker).to_contain_text(run_id(50)[:8] + "…")
        await expect(unknown_worker).to_contain_text("Expired")

        symbol = summary.locator(".lease-symbol")
        original_colour = await symbol.evaluate("(node) => getComputedStyle(node).color")
        await page.get_by_role("button", name="Project colour", exact=True).click()
        dialog = page.get_by_role("dialog", name="Project colour")
        await dialog.locator("label").filter(has_text="Cobalt").click()
        await expect(symbol).not_to_have_css("color", original_colour)
        await dialog.get_by_role("button", name="Save colour").click()
        await expect(dialog).not_to_be_visible()

        custom = rows.filter(has=page.locator(".lease-title", has_text=CUSTOM))
        await custom.locator("summary").click()
        await expect(custom.locator(".lease-details code").first).to_have_text(CUSTOM)
        await expect(custom.locator(".lease-full-owner")).to_have_text(REMOTE)
        for width in (1440, 1024, 768, 390, 320):
            await page.set_viewport_size({"width": width, "height": 900})
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            assert await rows.locator("summary").evaluate_all("""summaries => summaries.every(summary => {
                const title = summary.querySelector('.lease-title').getBoundingClientRect();
                const status = summary.querySelector('.badge').getBoundingClientRect();
                const chevron = summary.querySelector('.i-chevron-right').getBoundingClientRect();
                return title.right <= status.left && status.right <= chevron.left;
            })"""), width
            assert await custom.locator(".lease-details code").evaluate_all("""fields => fields.every(field => {
                const range = document.createRange();
                range.selectNodeContents(field);
                const bounds = field.parentElement.getBoundingClientRect();
                return [...range.getClientRects()].every(r => r.left >= bounds.left - 1 && r.right <= bounds.right + 1);
            })"""), width

        await summary.focus()
        await page.keyboard.press("Enter")
        await expect(worker.locator(".lease-details code").first).to_have_text(worker_name(37))
        await expect(worker.locator(".lease-details")).to_be_visible()
        with db:
            db.execute("UPDATE instance_leases SET OwnerInstanceId=?, ExpiresAtUtc=AcquiredAtUtc WHERE LeaseName=?",
                       (REMOTE, worker_name(37)))
        await page.clock.fast_forward(15_001)
        await expect(summary).to_contain_text("Expired")
        await expect(worker.locator(".lease-full-owner")).to_have_text(REMOTE)
        await expect(worker.locator(".lease-details")).to_be_visible()
        await expect(summary).to_be_focused()
        await page.keyboard.press("Space")
        await expect(worker.locator(".lease-details")).to_be_hidden()

        with db:
            db.execute("DELETE FROM instance_leases")
        await page.clock.fast_forward(15_001)
        await expect(panel.get_by_text("No coordination leases recorded")).to_be_visible()
        await expect(rows).to_have_count(0)
        await expect(panel.get_by_role("heading")).to_be_focused()
        await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "leases.db"
        settings = {"Orchestration__InstanceId": OWNER, "Orchestration__LeaseName": ""}
        with host(settings, database_path=path) as base_url, closing(sqlite3.connect(path)) as database:
            seed(database)
            asyncio.run(verify(base_url, database))
