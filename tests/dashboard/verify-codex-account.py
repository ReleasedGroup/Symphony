"""Exercise device enrollment, subscription model discovery and sign-out via the dashboard."""
import asyncio
from importlib import import_module
import json
from pathlib import Path
import shlex
import shutil
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
CLI = '''#!/usr/bin/env python3
import json, os, sys, threading, time, tomllib
from pathlib import Path
home = Path(os.environ["CODEX_HOME"])
control = Path(os.environ["FIXTURE_CONTROL"])
login_id = "9f128da7-12c3-4cb1-a86a-c0aaa6e874de"
def send(obj):
    print(json.dumps(obj), flush=True)
def approve():
    while not (control / "complete").exists():
        time.sleep(.02)
    (home / "auth.json").write_text("disposable fixture")
    send({"method":"account/login/completed","params":{"loginId":login_id,"success":True}})
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg: continue
    method = msg["method"]
    if method == "initialize": result = {"userAgent":"codex fixture"}
    elif method == "account/login/start":
        assert msg["params"] == {"type":"chatgptDeviceCode"}
        result = {"type":"chatgptDeviceCode","loginId":login_id,"verificationUrl":"https://auth.openai.com/codex/device","userCode":"TEST-CODE"}
        if (control / "bad-url").exists(): result["verificationUrl"] = "https://example.org/codex/device"
        threading.Thread(target=approve, daemon=True).start()
    elif method == "account/login/cancel": result = {"status":"canceled"}
    elif method == "account/read": result = {"account":{"type":"chatgpt","email":"person@example.org","planType":"plus"}}
    elif method == "account/logout":
        (home / "auth.json").unlink()
        result = {}
    elif method == "model/list":
        config = tomllib.loads((home / "config.toml").read_text())
        assert config["model_provider"] == "openai" and config["forced_login_method"] == "chatgpt"
        assert "OPENAI_API_KEY" not in os.environ and (home / "auth.json").exists()
        assert msg["params"]["includeHidden"] is False
        if (control / "catalog-unavailable").exists():
            send({"id":msg["id"],"error":{"code":-32603,"message":"offline fixture"}})
            continue
        model = {"model":"subscription-model","displayName":"Subscription model","isDefault":True}
        new_models = [
            {"model":"fixture-next","displayName":"Next subscription model",
             "supportedReasoningEfforts":[{"reasoningEffort":"high","description":"High fixture"}]},
            {"model":"fixture-hidden","displayName":"Private test model","hidden":True},
        ]
        models = ([model] if not (control / "retired").exists() else []) + (new_models if (control / "new-model").exists() else [])
        result = {"data":models,"nextCursor":None}
    else: raise AssertionError(method)
    send({"id":msg["id"],"result":result})
'''


async def verify(base, root):
    path = base + "/api/v1/config/codex/account"
    with urlopen(path) as response:
        assert response.headers["Cache-Control"] == "no-store"
        assert json.load(response)["account"] is None
    try:
        urlopen(Request(path + "/login", method="POST", data=b'{"id":"01234567-1234-4234-8234-123456789abc"}',
                        headers={"Origin":"https://example.org","Content-Type":"application/json"}))
        raise AssertionError("Foreign origin accepted")
    except HTTPError as error:
        assert error.code == 403
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 850})
        await page.goto(base + "/#config/codex")
        await page.get_by_role("button", name="Connect ChatGPT").click()
        await page.get_by_role("button", name="Get sign-in code").click()
        await expect(page.get_by_text("TEST-CODE", exact=True)).to_be_visible()
        await expect(page.get_by_role("link", name="Open OpenAI sign-in")).to_have_attribute("href", "https://auth.openai.com/codex/device")
        with urlopen(path) as response:
            assert b"TEST-CODE" not in response.read()
        await page.reload()
        await page.get_by_role("button", name="View sign-in").click()
        await page.get_by_role("button", name="Cancel sign-in").click()
        await expect(page.get_by_text("Sign-in cancelled.")).to_be_visible()
        (root / "bad-url").touch()
        await page.get_by_role("button", name="Get sign-in code").click()
        await expect(page.get_by_role("button", name="Refresh account")).to_be_visible()
        assert await page.get_by_role("link", name="Open OpenAI sign-in").count() == 0
        (root / "bad-url").unlink()
        await page.get_by_role("button", name="Refresh account").click()
        await page.get_by_role("button", name="Get sign-in code").click()
        await expect(page.get_by_text("TEST-CODE", exact=True)).to_be_visible()
        await page.set_viewport_size({"width": 320, "height": 760})
        assert await page.evaluate("document.querySelector('dialog').scrollWidth <= document.querySelector('dialog').clientWidth")
        (root / "complete").touch()
        await expect(page.get_by_text("person@example.org", exact=True)).to_be_visible(timeout=10000)
        await page.get_by_role("button", name="Close", exact=True).click()
        await page.clock.install()
        await page.get_by_role("button", name="Model and reasoning").click()
        model = page.locator("#codex-model")
        apply = page.get_by_role("button", name="Apply to draft")
        refresh = page.get_by_role("button", name="Refresh models")
        await expect(model).to_contain_text("Subscription model")
        await model.select_option("subscription-model")
        (root / "new-model").touch()
        await page.clock.fast_forward(300_100)
        await expect(model).to_contain_text("Next subscription model")
        await expect(model).to_have_value("subscription-model")
        assert await model.locator('option[value="fixture-hidden"]').count() == 0

        (root / "catalog-unavailable").touch()
        await refresh.click()
        await expect(page.locator(".model-dialog [role=status]")).to_contain_text("no available models")
        await expect(apply).to_be_disabled()
        (root / "catalog-unavailable").unlink()

        (root / "retired").touch()
        await refresh.click()
        await expect(model.locator('option[value="subscription-model"]')).to_be_disabled()
        await expect(apply).to_be_disabled()
        await model.select_option("fixture-next")
        await expect(apply).to_be_enabled()
        await page.get_by_role("button", name="Cancel", exact=True).click()
        await page.get_by_role("button", name="Manage account").click()
        await page.get_by_role("button", name="Disconnect account").click()
        await page.get_by_role("button", name="Disconnect", exact=True).click()
        await expect(page.get_by_text("ChatGPT disconnected.")).to_be_visible()
        with urlopen(path) as response:
            assert json.load(response)["account"] is None
        await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cli = root / "codex"
        cli.write_text(CLI)
        cli.chmod(0o700)
        shell = root / "test-path"
        shell.write_text("export PATH=" + shlex.quote(tmp) + ':"$PATH"\n')
        with host({"BASH_ENV": str(shell), "FIXTURE_CONTROL": tmp, "OPENAI_API_KEY": "disposable-fixture"}) as base:
            asyncio.run(verify(base, root))
