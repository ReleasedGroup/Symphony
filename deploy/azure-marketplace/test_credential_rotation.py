"""Marketplace credential version selection, activation, recovery and secret boundaries."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import credential_rotation as rotation
from credential_vault import CredentialVault, FIELDS, IMDS, RotationError
import package
from update_host import save_json

OLD, NEW, OTHER = "a"*32, "b"*32, "c"*32
VALUE = "disposable-provider-credential"
BASE = "https://fixture.vault.azure.net/secrets/"
RECORD = {**{field: BASE + kind for kind, field in FIELDS.items()},
          "githubOwner": "example", "githubRepo": "repo", "identityClientId": "fixture",
          "tenantId": "11111111-1111-1111-1111-111111111111", "entraClientId": "22222222-2222-2222-2222-222222222222"}


class TestHost:
    def __init__(self, coordinator, paused=False):
        self.coordinator = coordinator
        self.state = {"activeRuns": 0, "quiescent": True, "paused": paused, "updatedAtUtc": "start"}
        self.calls, self.fail_once, self.ready = [], False, True

    def control(self, action="status"):
        if action != "status":
            self.calls.append(action)
            self.state.update(paused=action == "pause", updatedAtUtc=action)
        return dict(self.state)

    def stop(self):
        self.calls.append("stop")
        self.ready = False

    def start(self):
        self.calls.append("start")
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("fixture")
        self.ready = True
        save_json(self.coordinator.active, {**rotation.read(self.coordinator.active), **rotation.read(self.coordinator.pins)})

    def require_ready(self):
        if not self.ready:
            raise RuntimeError("fixture")

    def api(self, path):
        assert path == "health"
        return b"Healthy"


class CredentialRotationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.record = self.base/"install.json"
        save_json(self.record, RECORD)
        self.coordinator = rotation.CredentialRotation(self.base/"credentials", self.base/"updates", self.record)
        save_json(self.coordinator.active, {field: RECORD[field]+"/"+OLD for field in FIELDS.values()})
        self.vault = Mock()
        self.vault.store.return_value = NEW
        self.vault.read.return_value = (NEW, VALUE)

    def request(self, kind="github", **args):
        return {"action": "rotate", "credential": kind, "requestId": "1"*32, "expectedVersion": OLD,
                "mode": "value", "value": VALUE, **args}

    def test_replacement_uses_one_version_drains_workers_and_restores_dispatch(self):
        for kind in FIELDS:
            with self.subTest(kind=kind):
                key = ({"github": "1", "openai": "2", "entra": "3"}[kind])*32
                req = self.request(kind, requestId=key)
                receipt = self.coordinator.submit(req, self.vault)
                self.assertEqual(receipt["phase"], "queued")
                self.assertEqual(self.coordinator.submit(req, self.vault), receipt)
                host = TestHost(self.coordinator, paused=kind=="entra")
                host.state.update(activeRuns=2, quiescent=False)
                self.coordinator.advance(host)
                self.assertEqual(rotation.read(self.coordinator.job)["activeRuns"], 2)
                self.assertNotIn("stop", host.calls)
                host.state.update(activeRuns=0, quiescent=True)
                self.coordinator.advance(host)
                state = self.coordinator.status()
                self.assertEqual(state["operation"]["phase"], "applied")
                self.assertEqual(next(row for row in state["credentials"] if row["id"] == kind)["currentVersion"], NEW)
                self.assertEqual(host.state["paused"], kind=="entra")
                self.assertFalse(self.coordinator.hold.exists())
                self.assertEqual(self.coordinator.submit(req, self.vault)["phase"], "applied")
        self.assertEqual(self.vault.store.call_count, 3)
        self.assertNotIn(VALUE, json.dumps(state))
        self.assertTrue(all(VALUE.encode() not in file.read_bytes() for file in self.base.rglob("*") if file.is_file()))

    def test_interrupted_receipt_is_preserved_when_a_new_rotation_begins(self):
        original = self.request()
        self.coordinator.submit(original, self.vault)
        self.coordinator.advance(TestHost(self.coordinator))
        (self.coordinator.state / "receipts" / original["requestId"]).unlink()
        self.coordinator.submit(self.request("openai", requestId="2" * 32), self.vault)
        self.assertEqual(self.coordinator.submit(original, self.vault)["phase"], "applied")
        self.assertEqual(self.vault.store.call_count, 2)

    def test_existing_versions_stale_requests_and_independent_maintenance(self):
        req = self.request(mode="stored", version=OTHER)
        del req["value"]
        with self.assertRaises(RotationError): self.coordinator.submit(dict(req, expectedVersion=NEW), self.vault)
        with self.assertRaises(RotationError): self.coordinator.submit(dict(req, version=BASE+"elsewhere"), self.vault)
        save_json(self.coordinator.updates/"private/transaction.json", {"phase": "draining"})
        with self.assertRaisesRegex(RotationError, "maintenance"): self.coordinator.submit(req, self.vault)
        (self.coordinator.updates/"private/transaction.json").unlink()
        self.vault.read.return_value = (OTHER, VALUE)
        self.coordinator.submit(req, self.vault)
        self.vault.read.assert_called_once_with(BASE+"github", OTHER)
        self.vault.store.assert_not_called()
        with self.assertRaisesRegex(RotationError, "maintenance"): self.coordinator.submit(self.request(requestId="2"*32), self.vault)
        host = TestHost(self.coordinator)
        host.state.update(activeRuns=1, quiescent=False)
        self.coordinator.advance(host)
        host.control("resume")
        self.coordinator.advance(host)
        self.assertEqual(self.coordinator.status()["operation"]["phase"], "failed")
        self.assertNotIn("stop", host.calls)

    def test_failed_activation_restores_the_exact_previous_version_and_remains_paused_when_requested(self):
        self.coordinator.submit(self.request("entra"), self.vault)
        host = TestHost(self.coordinator, paused=True)
        host.fail_once = True
        self.coordinator.advance(host)
        self.assertEqual(host.calls, ["stop", "start", "stop", "start"])
        self.assertEqual(rotation.read(self.coordinator.pins)["oidcSecret"], BASE+"entra/"+OLD)
        self.assertTrue(host.state["paused"])
        self.assertFalse(self.coordinator.hold.exists())
        self.assertEqual(self.coordinator.status()["operation"]["phase"], "failed")

    def test_interrupted_remote_write_never_repeats_and_interrupted_switch_recovers(self):
        self.vault.store.side_effect = OSError("lost response")
        with self.assertRaises(OSError): self.coordinator.submit(self.request(), self.vault)
        host = TestHost(self.coordinator)
        self.coordinator.advance(host)
        self.assertEqual(self.coordinator.submit(self.request(), self.vault)["phase"], "failed")
        self.vault.store.assert_called_once()
        self.assertEqual(rotation.read(self.coordinator.pins)["githubSecret"], BASE+"github/"+OLD)
        self.vault.store.side_effect = None
        self.coordinator.submit(self.request(requestId="2"*32), self.vault)
        job = rotation.read(self.coordinator.job)
        self.coordinator.mark(job, "switching", "fixture", priorPaused=True, pauseRevision="start")
        host.state["paused"] = True
        self.coordinator.pin(job, NEW)
        host.ready = False
        self.coordinator.advance(host)
        self.assertEqual(self.coordinator.status()["operation"]["phase"], "failed")
        self.assertEqual(rotation.read(self.coordinator.active)["githubSecret"], BASE+"github/"+OLD)

    def test_definitive_vault_denial_preserves_original_reference_and_chatgpt_only_is_unavailable(self):
        self.vault.store.side_effect = RotationError(403, "No write access")
        with self.assertRaises(RotationError): self.coordinator.submit(self.request(), self.vault)
        self.assertEqual(rotation.read(self.coordinator.pins), {})
        save_json(self.record, {**RECORD, "codexSecret": "", "codexAuthentication": "chatgpt"})
        row = next(row for row in self.coordinator.status()["credentials"] if row["id"] == "openai")
        self.assertFalse(row["configured"])
        with self.assertRaises(RotationError): self.coordinator.submit(self.request("openai", requestId="2"*32), self.vault)

    def test_socket_checks_gateway_proof_before_processing_data(self):
        proof = self.base/"proof"
        proof.write_text(hashlib.sha256(b"a"*64).hexdigest())
        with patch.object(rotation, "PROOF", proof), patch.object(rotation, "CredentialRotation", return_value=self.coordinator):
            for raw in ({"action":"status"}, {"action":"status","proof":"b"*64}):
                with self.assertRaisesRegex(RotationError, "operator"): rotation.handle(json.dumps(raw))
            status, info = rotation.handle(json.dumps({"action":"status", "proof":"a"*64}))
            self.assertEqual(status, 200)
            self.assertNotIn(VALUE, json.dumps(info))

    def test_provider_checks_use_only_the_configured_destinations_and_sanitized_errors(self):
        transport = Mock()
        vault = CredentialVault(RECORD, transport)
        transport.return_value = (200, {})
        vault.verify("github", VALUE)
        self.assertEqual(transport.call_args.args[0], "https://api.github.com/repos/example/repo")
        self.assertEqual(transport.call_args.kwargs["headers"]["Authorization"], "Bearer "+VALUE)
        transport.return_value = (403, {"error": {"message": "Missing scopes: api.model.read"}})
        vault.verify("openai", VALUE)
        transport.return_value = (200, {"access_token": "disposable"})
        vault.verify("entra", VALUE)
        self.assertIn("/"+RECORD["tenantId"]+"/oauth2/v2.0/token", transport.call_args.args[0])
        self.assertEqual(parse_qs(transport.call_args.kwargs["body"].decode())["client_secret"], [VALUE])
        for kind in FIELDS:
            transport.return_value = (401, {"error": {"message": VALUE}})
            with self.assertRaises(RotationError) as rejected: vault.verify(kind, VALUE)
            self.assertNotIn(VALUE, str(rejected.exception))
        transport.side_effect = [(200, {"access_token": "azure-fixture"}), (200, {"id": BASE+"other/"+NEW, "value": VALUE})]
        with self.assertRaisesRegex(RotationError, "configured secret"): vault.read(BASE+"github", NEW)
        self.assertTrue(transport.call_args_list[-2].args[0].startswith(IMDS+"?"))
        transport.side_effect = RotationError(502, "fixture connectivity failure")
        with self.assertRaisesRegex(RotationError, "version history"): vault.store(BASE+"github", VALUE)

    def test_launcher_loads_the_pinned_version_and_records_only_its_id(self):
        source = (package.ROOT/"bootstrap.sh").read_text()
        start = source.index("secret() {")
        function = source[start:source.index("\ngh=$(secret", start)]
        (self.base/"tmp").mkdir()
        curl = self.base/"curl"
        curl.write_text('#!/bin/sh\nfor url do :; done\ncase "$url" in *"?api-version=7.4") ;; *) exit 1;; esac\n'
            'printf \'%s\\n\' "$url" > "$tmp/request"\ncat "$RESPONSE" > "$tmp/vault-response"\nprintf 200\n')
        curl.chmod(0o755)
        script = 'set -eu\np() { jq -er "$1" "$RECORD"; }\n' + function + '\nsecret "$FIELD"'
        save_json(self.coordinator.pins, {"githubSecret":BASE+"github/"+NEW})
        response = self.base/"response"
        save_json(response, {"id":BASE+"github/"+NEW,"value":VALUE})
        for field in (".githubSecret",".githubWriteSecret"):
            save_json(self.record, {**RECORD, "githubWriteSecret":RECORD["githubSecret"]})
            env = {**os.environ, "PATH":str(self.base)+":"+os.environ["PATH"], "RECORD":str(self.record), "FIELD":field,
                   "state":str(self.base), "tmp":str(self.base/"tmp"), "RESPONSE":str(response), "token":"fixture"}
            run = subprocess.run(["bash","-c",script], env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), VALUE)
            self.assertEqual((self.base/"tmp/request").read_text().strip(), BASE+"github/"+NEW+"?api-version=7.4")
            self.assertEqual((self.base/"tmp/active.githubSecret").read_text(), BASE+"github/"+NEW)
        save_json(response, {"id":BASE+"foreign/"+NEW,"value":VALUE})
        run = subprocess.run(["bash","-c",script], env={**env,"FIELD":".githubSecret"}, capture_output=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertNotIn(VALUE.encode(), run.stdout+run.stderr)
        save_json(self.coordinator.pins, {"githubSecret": BASE + "foreign/" + NEW})
        (self.base / "tmp/request").unlink()
        run = subprocess.run(["bash", "-c", script], env={**env, "FIELD": ".githubSecret"}, capture_output=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse((self.base / "tmp/request").exists())

    def test_marketplace_grants_write_only_at_configured_provider_secret_scopes(self):
        resources = package.main_template()["resources"]
        grants = [r for r in resources if r["type"]=="Microsoft.Authorization/roleAssignments"
                  and package.SECRETS_OFFICER_ROLE in r["properties"]["roleDefinitionId"]
                  and "variables('managedIdentity')" in r["properties"]["principalId"]]
        self.assertEqual(len(grants), 3)
        for field in FIELDS.values():
            name = package.SECRET_INPUTS[field][1]
            grant = next(g for g in grants if "/secrets/"+name+"'" in g["scope"])
            self.assertIn("parameters('credentialMode'), 'provision'", grant["condition"])
            if field == "codexSecret": self.assertIn("apiKey", grant["condition"])
        self.assertNotIn("lease-signing-key", json.dumps(grants))
