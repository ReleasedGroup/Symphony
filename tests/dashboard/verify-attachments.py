"""Verify the issue UI and real authenticated HTTP transfer with a disposable GitHub source."""
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import secrets
import shutil
import threading

from playwright.async_api import async_playwright, expect

host = import_module("verify-dispatch").host
ORIGIN = "https://operator.example"

class GitHub(BaseHTTPRequestHandler):
    def reply(self, status, body, kind="application/json"):
        data = json.dumps(body).encode() if kind == "application/json" else body
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.reply(200, {"data": {"repository": {"issue": {"closedByPullRequestsReferences": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})

    def do_GET(self):
        if self.path == "/repos/fixture/dispatch/issues/26":
            origin = f"http://127.0.0.1:{self.server.server_port}"
            marker = "https://img.marker.io/s/0123456789abcdef01234567"
            self.reply(200, {"state": "open", "body": f"[export]({origin}/user-attachments/files/101/export.json)\n[diagram]({origin}/user-attachments/files/102/diagram.pdf)",
                             "body_html": f'<a href="{marker}/0?code=example"><img alt="screen.png" src="{marker}/2?code=example"></a>'})
        elif self.path.startswith("/repos/fixture/dispatch/issues/26/"):
            self.reply(200, [])
        elif self.path == "/user-attachments/files/102/diagram.pdf":
            assert self.headers["Authorization"] == "Bearer disposable"
            self.reply(200, b"%PDF-fixture", "application/pdf")
        else:
            self.reply(404, {})

    def log_message(self, *args): pass

async def verify(base, proof):
    gateway = {"Origin": ORIGIN, "X-Symphony-Options-Proof": proof}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        path = "/api/v1/config/issue-attachments/26"
        assert (await page.request.get(base + path)).status == 403
        listed = await page.request.get(base + path, headers=gateway)
        assert listed.ok
        attachments = (await listed.json())["attachments"]
        file = next(item for item in attachments if item["name"] == "export.json")
        screenshot = next(item for item in attachments if item["name"] == "screen.png")
        assert screenshot["openUrl"].endswith("/fixture/dispatch/issues/26") and "code=" not in json.dumps(attachments)
        denied = await page.request.put(base + path + "/" + file["id"], data=b"fixture", headers={
            **gateway, "Origin": "https://another.example", "Content-Type": "application/octet-stream"})
        assert denied.status == 403

        async def edge(route):
            response = await route.fetch(headers={**route.request.headers, **gateway}, timeout=120000)
            await route.fulfill(response=response)
        await page.route("**/api/v1/config/issue-attachments/**", edge)
        await page.goto(base + "/#issue/%2326")
        panel = page.locator("#issue-attachments")
        await panel.get_by_role("button", name="View attachments").click()
        await expect(panel.get_by_role("link", name="screen.png")).to_have_attribute("href", screenshot["openUrl"])
        row = panel.get_by_role("listitem").filter(has_text="export.json")
        await row.get_by_role("button", name="Download", exact=True).click()
        await expect(panel.get_by_role("status")).to_contain_text("HTTP 404")
        await page.set_viewport_size({"width": 390, "height": 844})
        # Exercise Kestrel's raw-body override above the standard 30 MB request maximum.
        payload = b'{"value":"' + b"x" * (31 * 1024 * 1024) + b'"}'
        await row.get_by_label("Upload original for export.json").set_input_files({
            "name": "export.json", "mimeType": "application/json", "buffer": payload})
        await expect(row.get_by_text("Operator copy", exact=False)).to_be_visible(timeout=120000)
        result = await page.request.get(base + path, headers=gateway)
        saved = next(f["saved"] for f in (await result.json())["attachments"] if f["id"] == file["id"])
        assert saved["size"] == len(payload) and saved["sha256"] == hashlib.sha256(payload).hexdigest()
        pdf = panel.get_by_role("listitem").filter(has_text="diagram.pdf")
        await pdf.get_by_role("button", name="Download", exact=True).click()
        await expect(pdf.get_by_text("Downloaded", exact=False)).to_be_visible()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.once("dialog", lambda d: d.accept())
        await row.get_by_role("button", name="Remove copy").click()
        await expect(row.get_by_role("button", name="Download", exact=True)).to_be_enabled()
        await browser.close()

if __name__ == "__main__":
    proof = secrets.token_hex(32)
    with ThreadingHTTPServer(("127.0.0.1", 0), GitHub) as git:
        thread = threading.Thread(target=git.serve_forever, daemon=True)
        thread.start()
        try:
            env = {"MarketplaceReporting__Origin": ORIGIN, "MarketplaceReporting__ProofHash": hashlib.sha256(proof.encode()).hexdigest()}
            with host(env, tracker_endpoint=f"http://127.0.0.1:{git.server_port}/graphql") as base:
                asyncio.run(verify(base, proof))
        finally:
            git.shutdown()
            thread.join()
    print("Passed issue attachment download, private-file fallback and full-size HTTP upload.")
