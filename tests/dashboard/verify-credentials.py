"""Exercise the real dashboard, protected HTTP routes and VM socket with disposable provider responses."""
import asyncio
from contextlib import contextmanager, ExitStack
import hashlib
from importlib import import_module
import json
from pathlib import Path
import secrets
import shutil
import socketserver
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import parse_qs

from playwright.async_api import async_playwright, expect

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/azure-marketplace"))
import credential_rotation as rotation
from credential_vault import CredentialVault, FIELDS, IMDS, RotationError
from test_credential_rotation import BASE, NEW, OLD, RECORD, TestHost, VALUE
from update_host import save_json

run_host = import_module("verify-dispatch").host
ORIGIN = "https://instance.example"
ROUTE = "/api/v1/config/credentials"
REJECTED = "disposable-expired-secret"


@contextmanager
def credential_service(root):
    record = root / "install.json"
    save_json(record, RECORD)
    coordinator = rotation.CredentialRotation(root / "credentials", root / "updates", record)
    save_json(coordinator.active, {field: RECORD[field] + "/" + OLD for field in FIELDS.values()})
    coordinator.hold.parent.mkdir(parents=True)
    proof = secrets.token_hex(32)
    digest = hashlib.sha256(proof.encode()).hexdigest()
    proof_path = root / "proof-hash"
    proof_path.write_text(digest)
    writes = []

    def transport(url, **options):
        if url.startswith(IMDS + "?"):
            return 200, {"access_token": "fixture-managed-identity"}
        if url.startswith(BASE):
            reference = url.split("?")[0]
            if options.get("method") == "PUT":
                assert json.loads(options["body"]) == {"value": VALUE}
                writes.append(reference)
            return 200, {"value": VALUE, "id": reference.removesuffix("/" + NEW) + "/" + NEW}
        if url.startswith("https://login.microsoftonline.com/"):
            if parse_qs(options["body"].decode())["client_secret"] == [REJECTED]:
                return 401, {"error_description": REJECTED}
            return 200, {"access_token": "fixture-entra-token"}
        assert url in ("https://api.github.com/repos/example/repo", "https://api.openai.com/v1/models")
        assert options["headers"]["Authorization"] == "Bearer " + VALUE
        return 200, {}

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                status, body = rotation.handle(self.rfile.readline(16385))
            except RotationError as error:
                status, body = error.status, {"error": {"message": str(error)}}
            reply = json.dumps({"status": status, "body": body}).encode()
            assert VALUE.encode() not in reply and REJECTED.encode() not in reply
            self.wfile.write(reply + b"\n")

    sock = str(root / "rotate.sock")
    env = {"MarketplaceReporting__Origin": ORIGIN, "MarketplaceReporting__ProofHash": digest,
           "MarketplaceCredentials__SocketPath": sock, "MarketplaceUpdates__Directory": str(coordinator.updates)}
    with ExitStack() as stack:
        for name, value in {"RECORD": record, "PROOF": proof_path, "LOCK": str(root / "lock"),
                            "CredentialRotation": lambda: coordinator, "wake_worker": lambda: None,
                            "CredentialVault": lambda r: CredentialVault(r, transport)}.items():
            stack.enter_context(patch.object(rotation, name, value))
        server = stack.enter_context(socketserver.ThreadingUnixStreamServer(sock, Handler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        yield env, proof, coordinator, writes


async def verify(base, proof, coordinator, writes):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=shutil.which("google-chrome") or shutil.which("chromium"))
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        gateway = {"Origin": ORIGIN, "X-Symphony-Options-Proof": proof}
        assert (await page.request.get(base + ROUTE)).status == 403
        invalid_origin = {**gateway, "Origin": "https://different.example"}
        body = {"mode": "stored", "version": "", "expectedVersion": OLD, "requestId": "1"*32}
        assert (await page.request.post(base + ROUTE + "/github/rotate", headers=invalid_origin, data=body)).status == 403
        status = await page.request.get(base + ROUTE, headers=gateway)
        assert status.ok and "no-store" in status.headers["cache-control"]
        assert len((await status.json())["credentials"]) == 3

        async def inject_gateway(route):
            response = await route.fetch(headers={**route.request.headers, **gateway})
            await route.fulfill(response=response)

        await page.route("**/api/v1/config/credentials**", inject_gateway)
        await page.goto(base + "/#instance/credentials")
        view = page.locator("#view-credentials")
        await expect(view.get_by_role("heading", name="Provider credentials")).to_be_visible()
        assert await view.get_by_role("listitem").count() == 3
        modal = page.get_by_role("dialog")
        rotate_github = view.get_by_role("button", name="Rotate GitHub token")
        await rotate_github.click()
        secret = modal.get_by_label("New personal access token")
        await expect(secret).to_have_attribute("type", "password")
        await expect(secret).to_have_value("")
        await secret.fill(VALUE)
        await modal.get_by_role("button", name="Verify and rotate").click()
        await expect(view.get_by_text("Queued", exact=True)).to_be_visible()
        await expect(rotate_github).to_be_disabled()

        host = TestHost(coordinator)
        host.state.update(activeRuns=1, quiescent=False)
        coordinator.advance(host)
        refresh = view.get_by_role("button", name="Refresh status")
        await refresh.click()
        await expect(view.get_by_text("Draining workers")).to_be_visible()
        await expect(view.get_by_text("Active workers · 1")).to_be_visible()
        host.state.update(activeRuns=0, quiescent=True)
        coordinator.advance(host)
        await refresh.click()
        await expect(view.get_by_text("Active", exact=True)).to_be_visible()
        await expect(view.get_by_role("listitem").first.locator("code")).to_have_attribute("title", NEW)
        assert not host.state["paused"]

        await page.set_viewport_size({"width": 390, "height": 844})
        rotate_openai = view.get_by_role("button", name="Rotate OpenAI API key")
        await rotate_openai.click()
        await modal.get_by_label("Existing Key Vault version").check()
        await expect(modal.get_by_label("Key Vault version ID")).to_be_empty()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await modal.get_by_role("button", name="Verify and rotate").click()
        await expect(view.get_by_text("Queued", exact=True)).to_be_visible()
        coordinator.advance(host)
        await refresh.click()
        await expect(view.get_by_text("Active", exact=True)).to_be_visible()
        assert writes == [BASE + "github"]

        rotate_entra = view.get_by_role("button", name="Rotate Microsoft Entra client secret")
        await rotate_entra.click()
        await modal.get_by_label("New client secret value").fill(REJECTED)
        await modal.get_by_role("button", name="Verify and rotate").click()
        await expect(modal.get_by_role("status")).to_contain_text("Microsoft Entra could not authenticate")
        await expect(modal.get_by_label("New client secret value")).to_have_value("")
        await modal.get_by_label("New client secret value").fill(VALUE)
        await modal.get_by_role("button", name="Verify and rotate").click()
        await expect(view.get_by_text("Queued", exact=True)).to_be_visible()
        host.control("pause")
        coordinator.advance(host)
        await refresh.click()
        await expect(view.get_by_text("Active", exact=True)).to_be_visible()
        assert host.state["paused"] and writes == [BASE + "github", BASE + "entra"]
        await rotate_entra.click()
        await modal.get_by_role("button", name="Cancel").click()
        await expect(rotate_entra).to_be_focused()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        saved = await page.evaluate("JSON.stringify([localStorage, sessionStorage])")
        displayed = await page.content()
        for value in (VALUE, REJECTED):
            assert value not in saved and value not in displayed
            assert all(value.encode() not in path.read_bytes() for path in coordinator.state.rglob("*") if path.is_file())

        save_json(coordinator.hold, True)
        blocked = await page.request.post(base + "/api/v1/management/resume", headers=gateway)
        assert blocked.status == 409 and "rotation" in (await blocked.json())["error"]["message"]
        coordinator.hold.unlink()
        await browser.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, credential_service(Path(tmp)) as service:
        env, proof, coordinator, writes = service
        with run_host(env) as base:
            asyncio.run(verify(base, proof, coordinator, writes))
    print("Passed credential rotation through the protected dashboard and VM socket.")
