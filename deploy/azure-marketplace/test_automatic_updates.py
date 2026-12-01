"""Release selection, interrupted maintenance and private backups (SPEC §13.8, §17.4)."""
from datetime import datetime, timedelta, timezone
import io
import base64
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import marketplace_update as updater
import package
import release_update_assets
import update_feed as feed
import update_volume as volume
from update_host import MarketplaceHost, save_json
import zipfile


def published(tag, **fields):
    return {"tag_name": tag, "draft": False, "prerelease": False, **fields}


class ReleaseTests(unittest.TestCase):
    def test_expired_cdn_redirect_retries_the_same_release_asset(self):
        url = feed.DOWNLOAD + "v1.2.3/" + feed.MANIFEST
        with patch.object(feed, "urlopen", side_effect=[HTTPError(url, 618, "jwt:expired", None, io.BytesIO()),
                                                        io.BytesIO(b"asset")]) as get:
            self.assertEqual(feed.fetch(url), b"asset")
            self.assertEqual(get.call_args_list[0].args[0].full_url, url)
            self.assertTrue(get.call_args_list[1].args[0].full_url.startswith(url + "?retry="))
        with patch.object(feed, "urlopen", side_effect=HTTPError(url, 403, "Forbidden", None, None)) as get:
            with self.assertRaises(HTTPError):
                feed.fetch(url)
            get.assert_called_once()

    def test_latest_uses_githubs_selection_and_never_downgrades(self):
        for tag, fields, expected in (("v2.0.0", {}, "v2.0.0"), ("V2.0.0", {}, "V2.0.0"), ("2.0.0", {}, "2.0.0"),
                                      ("V00.01.034", {}, None), ("v0.1.34", {}, None),
                                      ("v0.1.20", {}, None), ("v2.0.0", {"draft": True}, None),
                                      ("v2.0.0", {"prerelease": True}, None), ("v2.0.0-beta.1", {}, None)):
            get = Mock(return_value=json.dumps(published(tag, **fields)))
            self.assertEqual(feed.discover("v0.1.34", "latest", get), expected)
            get.assert_called_once_with(feed.API + "/releases/latest")

    def test_patch_line_uses_numeric_versions_and_only_published_stable_releases(self):
        def get(url, *args):
            if url.endswith("per_page=100&page=1"):
                return json.dumps([{"name": f"v2.0.{n}"} for n in range(100)])
            if url.endswith("per_page=100&page=2"):
                return json.dumps([{"name": tag} for tag in
                                   ("1.2.9", "V1.2.10", "v1.2.11", "v1.2.12", "v1.2.13", "v1.3.0", "v1.2.15-beta.1")])
            tag = url.rsplit("/", 1)[1]
            if tag == "v1.2.13":
                raise HTTPError(url, 404, "No release", None, None)
            return json.dumps(published(tag, prerelease=tag == "v1.2.12", draft=tag == "v1.2.11"))
        self.assertEqual(feed.discover("V1.2.8", "patch", get), "V1.2.10")
        self.assertIsNone(feed.discover("v1.2.10", "patch", get))

    def test_authenticate_requires_correct_workflow_tag_and_issuer(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(feed, "fetch", return_value=b'{}'), \
                patch.object(feed, "verifier", return_value="/pinned/cosign"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as call:
            with self.assertRaisesRegex(ValueError, "signature"):
                feed.authenticate("v1.2.3", Path(tmp))
            argv = call.call_args.args[0]
            self.assertIn(feed.WORKFLOW + "@refs/tags/v1.2.3", argv)
            self.assertIn(feed.ISSUER, argv)

    def test_release_assets_bind_the_zip_image_and_host_bytes(self):
        image = feed.REGISTRY + "@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "package.zip"
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr("mainTemplate.json", json.dumps(package.main_template(image)))
            release_update_assets.build(archive, "v1.2.3", "b" * 40, image, root)
            manifest = json.loads((root / feed.MANIFEST).read_text())
            self.assertEqual(set(manifest["hostFiles"]), set(package.HOST_COMPONENTS))
            self.assertNotIn("@@", (root / "symphony-enroll-updates.sh").read_text())
            with self.assertRaises(ValueError):
                release_update_assets.build(archive, "v1.2.3", "b" * 40, image[:-1] + "b", root)
            altered = package.main_template(image)
            altered["variables"]["hostManifest"] = base64.b64encode(("0" * 64 + "  bootstrap.sh\n").encode()).decode()
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr("mainTemplate.json", json.dumps(altered))
            with self.assertRaisesRegex(ValueError, "tagged release source"):
                release_update_assets.build(archive, "v1.2.3", "b" * 40, image, root)
            for override in ({"image": "ghcr.io/example/any:latest"}, {"version": "v1.2.4"},
                             {"revision": "main"}, {"hostFiles": {"bootstrap.sh": "a" * 64, "../x": "b" * 64}}):
                with self.assertRaises(ValueError):
                    feed.validate_manifest(manifest | override, "v1.2.3")
            bundle = root / "host"
            bundle.mkdir()
            for name in manifest["hostFiles"]:
                (bundle / name).write_bytes((package.ROOT / name).read_bytes())
            host = MarketplaceHost(root)
            host.verify_files(manifest)
            (bundle / "bootstrap.sh").write_text("corrupted")
            with self.assertRaisesRegex(ValueError, "checksum"):
                host.verify_files(manifest)

    def test_marketplace_defaults_to_manual_and_preserves_existing_install_records(self):
        template = package.main_template()
        self.assertEqual(template["parameters"]["updateChannel"]["defaultValue"], "manual")
        self.assertEqual(set(template["parameters"]["updateChannel"]["allowedValues"]), {"manual", "latest", "patch"})
        self.assertEqual(template["parameters"]["maintenanceDurationMinutes"]["defaultValue"], 120)


class Host:
    def __init__(self):
        self.tag = "v0.1.34"
        self.paused, self.active, self.revision = False, 0, 0
        self.fail, self.block_resume = False, False
        self.events = []

    def running_version(self):
        return self.tag

    def current_image(self):
        return "old-digest"

    def control(self, action="status"):
        if action != "status":
            self.events.append(action)
            if action == "resume" and self.block_resume:
                raise RuntimeError("Lease pending.")
            self.paused = action == "pause"
            self.revision += 1
        return {"paused": self.paused, "activeRuns": self.active, "pendingRetries": 4,
                "quiescent": self.paused and not self.active, "updatedAtUtc": self.revision}

    def stage_release(self, release):
        self.events.append("stage")

    def stop(self):
        assert self.paused and not self.active
        self.events.append("stop")

    def backup(self, old):
        self.events.append("backup")

    def install(self, release):
        self.events.append("install")
        self.tag = release["version"]
        if self.fail:
            raise RuntimeError("Candidate health failed.")

    def rollback(self, old, tag):
        assert self.paused
        self.events.append("rollback")
        self.tag = tag

    def start(self):
        self.events.append("start")

    def healthy(self, old, tag, require_pause=True):
        assert self.tag == tag and (self.paused or not require_pause)
        self.events.append("healthy")


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.at = datetime(2026, 12, 1, 2, 15, tzinfo=timezone.utc)
        self.settings = dict(updater.DEFAULT, channel="latest")
        self.policy_path = self.base / "preferences/policy.json"
        save_json(self.policy_path, self.settings)
        self.host = Host()
        self.find = Mock(side_effect=lambda installed, _: "v0.2.0" if installed == "v0.1.34" else None)
        self.verify = Mock(return_value={"version": "v0.2.0", "image": "new-digest"})
        self.restart()

    def restart(self):
        self.app = updater.Updater(self.base, self.host, lambda: self.at, self.find, self.verify)

    def test_midnight_window(self):
        policy = dict(self.settings, startUtc="23:30", durationMinutes=120)
        start, end = updater.window(policy, self.at.replace(hour=0))
        self.assertEqual((start.day, start.hour, end.day, end.hour), (30, 23, 1, 1))
        self.assertEqual(updater.window(policy, end)[0], start + timedelta(days=1))

    def test_manual_and_outside_window_only_check_for_release(self):
        for channel, at in [("manual", 2), ("latest", 20)]:
            self.at = self.at.replace(hour=at)
            save_json(self.policy_path, dict(self.settings, channel=channel))
            self.app.tick()
            self.assertEqual(self.host.events, [])
            self.assertEqual(self.app.status["phase"], "available")

    def test_invalid_policy_and_unsigned_release_leave_engine_running(self):
        self.verify.side_effect = ValueError("Incorrect signature")
        with self.assertRaisesRegex(ValueError, "signature"):
            self.app.tick()
        with self.assertRaisesRegex(RuntimeError, "signature"):
            self.app.tick()
        self.verify.assert_called_once()
        self.assertEqual(self.host.events, [])
        self.policy_path.unlink()
        self.policy_path.symlink_to(self.base / "private/discovery.json")
        with self.assertRaises(OSError):
            self.app.tick()

    def test_restart_continues_drain_and_preserves_retry_queue(self):
        self.host.active = 2
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "draining")
        self.restart()
        self.app.tick()
        self.host.active = 0
        self.app.tick()
        self.assertEqual(self.host.events, ["stage", "pause", "stop", "backup", "install", "resume"])
        self.assertEqual(self.app.status["installedVersion"], "v0.2.0")
        self.assertIsNone(self.app.status["availableVersion"])
        self.assertFalse(self.app.journal.exists())
        self.app.tick()
        self.assertEqual(self.host.events.count("install"), 1)

    def test_incomplete_promotion_waits_and_rechecks_without_pausing(self):
        self.verify.side_effect = feed.PendingPromotion("Awaiting signed files.")
        self.app.tick()
        self.restart()
        self.app.tick()
        self.verify.assert_called_once()
        self.assertEqual(self.app.status["phase"], "pending-release")
        self.assertEqual(self.host.events, [])
        self.at += timedelta(minutes=11)
        self.verify.side_effect = None
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "updated")

    def test_interrupted_backup_is_retried_next_window_without_rollback(self):
        self.host.backup = Mock(side_effect=RuntimeError("Disk temporarily unavailable."))
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "deferred")
        self.assertFalse(self.host.paused)
        self.assertNotIn("rollback", self.host.events)
        self.app.tick()
        self.host.backup.assert_called_once()

    def test_expired_drain_waits_until_next_window(self):
        self.host.active = 1
        self.app.tick()
        self.at += timedelta(hours=2)
        self.app.tick()
        self.assertEqual(self.host.events, ["stage", "pause", "resume"])
        self.assertEqual(self.app.status["phase"], "deferred")
        self.app.tick()
        self.assertFalse(self.host.paused)
        self.at += timedelta(hours=22)
        self.host.active = 0
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "updated")

    def test_policy_change_during_drain_is_respected(self):
        self.host.active = 1
        self.app.tick()
        save_json(self.policy_path, dict(self.settings, channel="manual"))
        self.app.tick()
        self.assertFalse(self.host.paused)
        self.assertNotIn("stop", self.host.events)

    def test_operator_pause_after_resume_is_preserved(self):
        self.host.active = 1
        self.app.tick()
        self.host.control("resume")
        self.host.control("pause")
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "deferred")
        self.assertTrue(self.host.paused)

    def test_if_backup_outlasts_window_previous_engine_is_restarted(self):
        def slow_backup(old):
            self.at += timedelta(hours=3)
        self.host.backup = slow_backup
        self.app.tick()
        self.assertEqual(self.host.events, ["stage", "pause", "stop", "start", "healthy", "resume"])
        self.assertEqual(self.app.status["phase"], "deferred")

    def test_bad_candidate_is_rolled_back_and_held_until_new_version(self):
        self.host.fail = self.host.paused = True
        self.app.tick()
        self.assertEqual(self.host.events, ["stage", "stop", "backup", "install", "rollback"])
        self.assertEqual(self.app.status["installedVersion"], "v0.1.34")
        self.app.tick()
        self.assertEqual(self.host.events.count("stage"), 1)
        self.assertTrue(self.host.paused)

    def test_previous_dispatch_restored_after_lease_renewal(self):
        self.host.block_resume = True
        with self.assertRaisesRegex(RuntimeError, "Lease pending"):
            self.app.tick()
        self.restart()
        self.host.block_resume = False
        self.app.tick()
        self.assertEqual(self.app.status["phase"], "updated")
        self.assertEqual(self.host.events.count("install"), 1)
        self.assertNotIn("rollback", self.host.events)

    def test_interrupted_upgrade_recovers_before_resuming(self):
        self.host.active = 1
        self.app.tick()
        self.host.active = 0
        tx = json.loads(self.app.journal.read_bytes())
        self.app.mark(tx, "switching")
        self.restart()
        self.app.tick()
        self.assertEqual(self.host.events[-2:], ["rollback", "resume"])
        self.assertEqual(self.app.status["phase"], "failed")

    def test_restart_after_lost_pause_response_recognizes_own_pause(self):
        self.host.active = 1
        self.app.tick()
        tx = json.loads(self.app.journal.read_bytes())
        del tx["pauseRevision"]
        self.app.mark(tx, "requesting-pause")
        self.at += timedelta(hours=3)
        self.restart()
        self.app.tick()
        self.assertFalse(self.host.paused)
        self.assertEqual(self.host.events, ["stage", "pause", "resume"])


class BackupTests(unittest.TestCase):
    def test_wal_data_and_settings_survive_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            codex = Path(tmp) / "codex"
            root.mkdir()
            codex.mkdir()
            db = root / "symphony.db"
            config = codex / "config.toml"
            config.write_text("# saved")
            with patch.multiple(volume, ROOT=root, CODEX=codex, DB=db, FILES={"codex": config}):
                connection = sqlite3.connect(db)
                try:
                    connection.execute("PRAGMA journal_mode=WAL")
                    connection.execute("CREATE TABLE management_control(Id, Paused)")
                    connection.execute("INSERT INTO management_control VALUES(1,1)")
                    connection.execute("CREATE TABLE preserved(value)")
                    connection.execute("INSERT INTO preserved VALUES (42)")
                    connection.commit()
                    snapshot = io.BytesIO()
                    volume.backup(snapshot)
                finally:
                    connection.close()
                db.unlink()
                config.write_text("# changed")
                snapshot.seek(0)
                volume.restore(snapshot)
                connection = sqlite3.connect(db)
                try:
                    self.assertEqual(connection.execute("SELECT value FROM preserved").fetchone(), (42,))
                finally:
                    connection.close()
                self.assertEqual(config.read_text(), "# saved")
