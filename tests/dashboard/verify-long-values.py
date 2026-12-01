"""Verify that recorded numbers and opaque identifiers fit the status surface (SPEC §17.6)."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
from importlib import import_module
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
RUN = "b482ec9da1fe448d850d87d2371e60af"
ISSUE = "I_kwDOQkgktM7cz0GI" + RUN
SESSION = "019b76cf-835f-764c-81c0-13f7e5823149-" + RUN
TITLE = "Commit " + RUN * 2
WORKTREE = "/var/lib/symphony/worktrees/" + RUN * 2
OWNER = "symphony-" + RUN + ".australiaeast.cloudapp.azure.com"
PROVIDER_FIELD = "provider" + RUN * 2
WIDTHS = (320, 390, 600, 768, 800, 1024, 1440)


def set_totals(db, input_tokens, output_tokens):
    with db:
        db.execute("UPDATE runtime_totals SET InputTokens=?, OutputTokens=?, TotalTokens=?, SecondsRunning=60",
                   (input_tokens, output_tokens, input_tokens + output_tokens))


def seed(db):
    stamp = datetime.now(timezone.utc).isoformat(sep=" ")
    set_totals(db, 750_000, 249_999)
    with db:
        db.execute("UPDATE runtime_totals SET RateLimitsJson=?",
                   (json.dumps({"limitId": SESSION, "primary": {"usedPercent": 43, PROVIDER_FIELD: SESSION}}),))
        db.execute("""INSERT INTO issues_cache
            (IssueId, Identifier, Title, State, Url, LabelsJson, PullRequestsJson, BlockedByJson, CachedAtUtc)
            VALUES ('fixture', ?, ?, 'Open', 'https://github.com/example/test/issues/36', '[]', '[]', '[]', ?)""",
                   (ISSUE, TITLE, stamp))
        db.execute("""INSERT INTO runs
            (Id, IssueId, IssueIdentifier, OwnerInstanceId, Status, State, StartedAtUtc, SessionId,
             CleanupWorkspaceOnStop, TurnCount, InputTokens, OutputTokens, TotalTokens,
             LastReportedInputTokens, LastReportedOutputTokens, LastReportedTotalTokens)
            VALUES (?, 'fixture', ?, ?, 'running', 'Open', ?, ?, 0, 1, 0, 0, 0, 0, 0, 0)""",
                   (RUN, ISSUE, OWNER, stamp, SESSION))
        db.execute("""INSERT INTO workspace_records (IssueId, IssueIdentifier, WorkspacePath, BranchName, LastPreparedAtUtc)
            VALUES ('fixture', ?, ?, 'topic', ?)""", (ISSUE, WORKTREE, stamp))
        db.execute("""INSERT INTO event_log (IssueId, IssueIdentifier, RunId, SessionId, EventName, Level, Message, OccurredAtUtc)
            VALUES ('fixture', ?, ?, ?, 'worker_lease_renewal_failed', 'Warning', ?, ?)""", (ISSUE, RUN, SESSION, TITLE, stamp))


async def check_layout(page, selector, *, single_line=False):
    fields = page.locator(selector)
    await expect(fields.first).to_be_visible()
    for width in WIDTHS:
        await page.set_viewport_size({"width": width, "height": 900})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        failures = await fields.evaluate_all("""(fields, singleLine) => fields.filter(field => {
            const card = field.closest('.metric, .capacity, .panel, .quota-window, dialog');
            const bounds = [field, card].map(node => node.getBoundingClientRect());
            const range = document.createRange();
            range.selectNodeContents(field);
            const lines = [...range.getClientRects()].filter(rect => rect.width > 0);
            return (singleLine && lines.length !== 1) || lines.some(line => bounds.some(box =>
                line.left < box.left - 1 || line.right > box.right + 1));
        }).map(field => field.textContent)""", single_line)
        assert not failures, (width, failures)


async def check_model_dialog(page):
    model = "codex-" + RUN * 3

    async def model_options(route):
        await route.fulfill(json={
            "current": {"model": model, "reasoningEffort": "high"},
            "models": [{"model": model, "displayName": model, "isDefault": True, "defaultReasoningEffort": "high",
                        "reasoningEfforts": [{"effort": "high", "description": "Provider " + SESSION}]}],
        })

    await page.route("**/api/v1/config/codex/model-options", model_options)
    await page.get_by_role("link", name="Codex settings", exact=True).click()
    await page.get_by_role("button", name="Model and reasoning").click()
    dialog = page.get_by_role("dialog", name="Model and reasoning")
    await expect(dialog.get_by_label("OpenAI model")).to_have_value(model)
    await expect(dialog.locator("#reasoning-hint")).to_have_text("Provider " + SESSION)
    await check_layout(page, "#reasoning-hint")
    for width in WIDTHS:
        await page.set_viewport_size({"width": width, "height": 900})
        assert await dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1"), width
    await dialog.get_by_role("button", name="Cancel").click()


async def verify(base, db):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(locale="en-US", reduced_motion="reduce", has_touch=True)
        await page.goto(base)
        token_card = page.locator("#metric-grid a")
        await expect(token_card.locator("strong")).to_have_text("999,999")
        await page.locator("#auto-refresh").uncheck()
        await page.evaluate("document.fonts.ready")
        await check_layout(page, "#metric-grid a strong", single_line=True)
        await token_card.focus()
        await page.keyboard.press("Enter")
        recorded = page.locator(".rate-table tbody tr td:first-of-type")
        await expect(recorded).to_have_text(["999,999", "750,000", "249,999"])

        set_totals(db, 712_345_678_910_123, 222_345_678_910_123)
        await page.get_by_role("button", name="Refresh", exact=True).click()
        await expect(recorded).to_have_text(["934,691,357,820,246", "712,345,678,910,123", "222,345,678,910,123"])
        await expect(page.locator(".throughput-caption")).to_contain_text("Measured over")
        await expect(page.locator(".quota-window dd")).to_have_text(SESSION)
        await check_layout(page, ".throughput-value strong, .throughput-split dd, .rate-table td, #rate-limits dt, #rate-limits dd")

        await page.get_by_role("link", name="Overview", exact=True).click()
        await expect(token_card.locator("strong")).to_have_text("934.7T")
        await expect(token_card).to_have_accessible_name(
            "View rates and limits for 934,691,357,820,246 total tokens · 712,345,678,910,123 input · 222,345,678,910,123 output")
        await check_layout(page, "#metric-grid a strong", single_line=True)
        await check_layout(page, "#metric-grid small, #live-runs .issue-row strong, #activity-feed .activity-list strong")
        await page.set_viewport_size({"width": 320, "height": 900})
        await token_card.tap()
        await expect(recorded.first).to_be_visible()
        await expect(recorded.first).to_have_text("934,691,357,820,246")
        selected = await recorded.first.evaluate("""cell => {
            const selection = getSelection();
            selection.selectAllChildren(cell);
            const value = selection.toString();
            selection.removeAllRanges();
            return value;
        }""")
        assert selected == "934,691,357,820,246", repr(selected)
        await page.get_by_role("link", name="Overview", exact=True).click()

        await page.locator("#live-runs .issue-row").click()
        detail = page.locator("#issue-detail")
        await expect(detail.get_by_role("heading", name=ISSUE)).to_be_visible()
        await expect(detail.get_by_text(SESSION, exact=True)).to_be_visible()
        await expect(detail.get_by_text(WORKTREE, exact=True)).to_be_visible()
        await check_layout(page, "#issue-detail h2, #issue-detail .panel-head a, .detail-body h3, .detail-body .badge, #issue-detail dd")

        await page.get_by_role("link", name="View issue logs").click()
        await expect(page.locator("#log-body")).to_contain_text(f"Run {RUN} · Session {SESSION}")
        await check_layout(page, "#log-body td:nth-child(n+3)")
        await page.get_by_role("link", name="Instance", exact=True).click()
        await expect(page.locator("#instance-status dd").first).to_have_text(OWNER)
        await check_layout(page, "#instance-status dt, #instance-status dd")
        await check_model_dialog(page)
        await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dashboard.db"
        with host({"Orchestration__InstanceId": OWNER}, database_path=path) as base_url, closing(sqlite3.connect(path)) as database:
            seed(database)
            asyncio.run(verify(base_url, database))
