"""Offline tests for mac_nightly_backup.py: synthetic stores in a temporary folder, no PostgreSQL,
launchd, diskutil or notification; the second disk is an ordinary folder."""
from contextlib import closing
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_stack import HERE, FakeTree, SCRIPTS

DISK_HOME = {"DeviceIdentifier": "disk3s5", "APFSPhysicalStores": [{"APFSPhysicalStore": "disk0s2"}],
             "FilesystemType": "apfs", "VolumeUUID": "HOME"}
DISK_OTHER = {"DeviceIdentifier": "disk9s1", "APFSPhysicalStores": [{"APFSPhysicalStore": "disk8s2"}],
              "FilesystemType": "apfs", "VolumeUUID": "OTHER", "Encryption": True}


def shanghai(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text + "+08:00")


class NightlyCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.tree = FakeTree(self.root)
        self.addCleanup(lambda: [sys.modules.pop(n, None) for n in (*SCRIPTS, "mac_nightly_backup")])
        self.op = self.tree.load("mac_postgres_backup")
        self.nb = self.tree.load("mac_nightly_backup")
        self.assertIs(self.nb.op, self.op)
        self.disk = self.root / "disk"
        self.disk.mkdir()
        self._real_notify_dingtalk = self.nb.notify_dingtalk
        self.dingtalk_shown = []
        for target, value in ((self.nb, {
            "volume": self.volume,
            "notify": lambda text: self.shown.append(text),
            "notify_dingtalk": lambda text: self.dingtalk_shown.append(text),
        }), (self.op, {"pg_restore_list": lambda path: 42})):
            for name, replacement in value.items():
                patcher = patch.object(target, name, replacement)
                patcher.start()
                self.addCleanup(patcher.stop)
        self.shown = []
        self.clock = shanghai("2026-12-22T22:15:05")
        patcher = patch.object(self.op, "now_utc", lambda: self.clock.astimezone(dt.timezone.utc))
        patcher.start()
        self.addCleanup(patcher.stop)

    def volume(self, path):
        return DISK_OTHER if Path(path).is_relative_to(self.disk) else DISK_HOME

    # ---- synthetic attachment store
    def store(self):
        folder = self.nb.R2_ROOT / "miniflare-R2BucketObject"
        if not folder.is_dir():
            folder.mkdir(parents=True)
            (self.nb.R2_ROOT / "bucket/blobs").mkdir(parents=True)
            with closing(sqlite3.connect(folder / "a1.sqlite")) as c:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("CREATE TABLE _mf_objects(key TEXT PRIMARY KEY, blob_id TEXT, size INT, etag TEXT)")
                c.execute("CREATE TABLE _mf_multipart_parts(upload_id TEXT, blob_id TEXT, size INT, checksum_md5 TEXT)")
                c.commit()
        return folder / "a1.sqlite"

    def put(self, name, data):
        (self.store().parents[1] / "bucket/blobs" / name).write_bytes(data)
        with closing(sqlite3.connect(self.store())) as c:
            c.execute("INSERT INTO _mf_objects VALUES(?,?,?,?)", (name, name, len(data), hashlib.md5(data).hexdigest()))
            c.commit()

    def blob(self, base, name):
        return Path(base) / "r2/bucket/blobs" / name

    def later(self, **delta):
        self.clock += dt.timedelta(**delta)

    # ---- synthetic restore point, in the real three-file format
    def restore_point(self, hexid="0" * 12):
        name = f"daily-{self.op.now_utc().strftime('%Y%m%dT%H%M%SZ')}-{hexid}"
        folder = self.op.ARCHIVE_ROOT / name
        folder.mkdir(parents=True)
        (folder / self.op.DUMP_NAME).write_bytes(b"dump " + name.encode())
        manifest = {"status": "completed", "backupId": name, "completedAt": self.op.now_utc().isoformat(),
                    "database": {"name": self.op.DATABASE},
                    "dump": {"fileName": self.op.DUMP_NAME, "sizeBytes": (folder / self.op.DUMP_NAME).stat().st_size,
                             "sha256": self.op.sha256_file(folder / self.op.DUMP_NAME), "archiveEntryCount": 42}}
        (folder / self.op.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
        (folder / self.op.SIDECAR_NAME).write_text(self.op.sha256_file(folder / self.op.MANIFEST_NAME) + "\n")
        return name

    def names(self, root):
        return sorted(p.name for p in Path(root).iterdir())


class SlotTests(NightlyCase):
    def test_a_late_catch_up_does_not_cancel_the_next_night(self):
        slot = self.nb.latest_slot
        self.assertEqual(slot(shanghai("2026-12-22T08:44:00")), shanghai("2026-12-21T22:15:00"))
        self.assertEqual(slot(shanghai("2026-12-22T22:15:00")), shanghai("2026-12-22T22:15:00"))
        self.clock = shanghai("2026-12-22T08:44:00")
        self.restore_point()
        points = self.op.inventory(full=False)[0]
        self.assertTrue(self.nb.newest_since(points, slot(shanghai("2026-12-22T21:15:00"))))
        self.assertIsNone(self.nb.newest_since(points, slot(shanghai("2026-12-22T22:15:01"))))

    def test_one_backup_per_night_and_a_failed_step_does_not_stop_the_next(self):
        self.put("b1", b"one")
        with patch.object(self.op, "action_backup", side_effect=self.op.OperatorError("lock", "正在发布，请稍后备份")):
            first = self.nb.run_steps(self.nb.latest_slot(self.clock))
        self.assertEqual([first[k]["status"] for k in ("database", "attachments", "mirror")],
                         ["failed", "completed", "not_configured"])
        self.restore_point()
        with patch.object(self.op, "action_backup") as backup:
            again = self.nb.run_steps(self.nb.latest_slot(self.clock))
        backup.assert_not_called()
        self.assertEqual([again[k]["status"] for k in ("database", "attachments")], ["current", "current"])

    def test_alerts_on_the_second_failed_check_once_per_problem_and_night(self):
        failed = {"database": {"status": "failed", "reason": "磁盘空间不足"}}
        slot, state, shown = self.nb.latest_slot(self.clock), {}, []
        for _ in range(4):
            state, text = self.nb.update_state(state, slot, failed, self.clock)
            shown.append(text)
        self.assertEqual(shown, [None, "数据库备份未完成：磁盘空间不足", None, None])
        state, text = self.nb.update_state(state, slot, {"attachments": {"status": "completed", "warning": "缺失"}}, self.clock)
        self.assertEqual((text, state["incompleteChecks"]), ("附件备份：缺失", 0))
        state, text = self.nb.update_state(state, slot + dt.timedelta(days=1), failed, self.clock)
        self.assertEqual((text, state["incompleteChecks"]), (None, 1))

    def test_a_disk_away_for_three_days_is_reported(self):
        away, slot = {"mirror": {"status": "unavailable"}}, self.nb.latest_slot(self.clock)
        state = {"lastMirrorAt": self.clock.isoformat()}
        self.assertIsNone(self.nb.update_state(state, slot, away, self.clock + dt.timedelta(days=2))[1])
        self.assertIn("没有接入", self.nb.update_state(state, slot, away, self.clock + dt.timedelta(days=4))[1])

    def test_a_running_backup_is_not_disturbed(self):
        self.op.STATE_DIR.mkdir(parents=True)
        with self.op.LOCK_PATH.open("a") as held, patch.object(self.nb, "run_steps") as steps:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.nb.action_run()["steps"]["database"]["phase"], "lock")
        steps.assert_not_called()


class AttachmentTests(NightlyCase):
    def test_snapshot_is_complete_independent_and_leaves_the_store_unchanged(self):
        self.put("b1", b"one")
        self.put("b2", b"two")
        before = {p: p.read_bytes() for p in self.nb.R2_ROOT.rglob("*") if p.is_file() and p.suffix != ".sqlite-shm"}
        result = self.nb.snapshot_attachments()
        self.assertEqual((result["objectCount"], result["totalBytes"]), (2, 6))
        self.assertNotIn("warning", result)
        folder = self.nb.ATTACHMENT_ROOT / result["backupId"]
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(self.names(folder / "r2/miniflare-R2BucketObject"), ["a1.sqlite"])
        self.blob(folder.parent / result["backupId"], "b1").write_bytes(b"ONE")
        self.assertEqual((self.nb.R2_ROOT / "bucket/blobs/b1").read_bytes(), b"one")
        with self.assertRaises(self.op.OperatorError):
            self.nb.read_snapshot(folder, folder.parent, full=True)

    def test_uncommitted_files_are_left_out_and_reading_adds_no_files(self):
        self.put("b1", b"one")
        (self.nb.R2_ROOT / "bucket/blobs/half").write_bytes(b"still uploading")
        folder = self.nb.ATTACHMENT_ROOT / self.nb.snapshot_attachments()["backupId"]
        self.assertEqual(self.names(folder / "r2/bucket/blobs"), ["b1"])
        self.nb.read_snapshot(folder, folder.parent, full=True)
        self.assertEqual(self.names(folder / "r2/miniflare-R2BucketObject"), ["a1.sqlite"])

    def test_a_file_deleted_while_copying_is_not_a_loss(self):
        self.put("b1", b"one")
        self.put("b2", b"two")
        real = self.nb.place

        def deleting(source, target, previous=None):
            if source.name == "b2":
                source.unlink()
                with closing(sqlite3.connect(self.store())) as c:
                    c.execute("DELETE FROM _mf_objects WHERE blob_id='b2'")
                    c.commit()
            return real(source, target, previous)
        with patch.object(self.nb, "place", deleting):
            result = self.nb.snapshot_attachments()
        self.assertEqual(result["objectCount"], 1)
        self.assertNotIn("warning", result)

    def test_rotation_never_drops_the_last_undamaged_snapshot(self):
        self.put("b1", b"one")
        self.put("b2", b"two")
        clean = self.nb.snapshot_attachments()["backupId"]
        (self.nb.R2_ROOT / "bucket/blobs/b1").unlink()
        (self.nb.R2_ROOT / "bucket/blobs/b2").write_bytes(b"tw0")
        made = []
        for _ in range(5):
            self.later(days=1)
            result = self.nb.snapshot_attachments()
            made.append(result["backupId"])
        self.assertIn("2 个文件", result["warning"])
        self.assertEqual(self.names(self.nb.ATTACHMENT_ROOT), sorted([clean, *made[-3:]]))
        self.assertEqual(self.blob(self.nb.ATTACHMENT_ROOT / clean, "b1").read_bytes(), b"one")

    def test_rotation_ignores_anything_it_did_not_make(self):
        self.put("b1", b"one")
        other = self.nb.ATTACHMENT_ROOT / "我的文件"
        other.mkdir(parents=True)
        stale = self.nb.ATTACHMENT_ROOT / ".attachments-20261201T000000Z-000000000000.incomplete"
        stale.mkdir()
        for _ in range(5):
            self.later(days=1)
            self.nb.snapshot_attachments()
        self.assertTrue(other.is_dir())
        self.assertFalse(stale.exists())
        self.assertEqual(len(self.names(self.nb.ATTACHMENT_ROOT)), 4)
        with self.assertRaises(self.op.OperatorError):
            self.nb.remove_backup(other, self.nb.ATTACHMENT_ROOT, "x")

    def test_a_failure_leaves_nothing_behind(self):
        self.put("b1", b"one")
        with patch.object(self.nb, "blob_problems", side_effect=self.nb.RunTimeout), self.assertRaises(self.nb.RunTimeout):
            self.nb.snapshot_attachments()
        self.assertEqual(self.names(self.nb.ATTACHMENT_ROOT), [])


class MirrorTests(NightlyCase):
    def setUp(self):
        super().setUp()
        self.target = self.disk / "备份"

    def test_target_must_be_another_physical_disk_and_an_own_folder(self):
        with self.assertRaisesRegex(self.op.OperatorError, "同一块物理磁盘"):
            self.nb.set_mirror(self.root / "same-disk")
        with patch.object(self.nb, "volume", lambda p: {**self.volume(p), "BusProtocol": "Disk Image"}), \
                self.assertRaisesRegex(self.op.OperatorError, "磁盘映像"):
            self.nb.set_mirror(self.target)
        with patch.dict(DISK_OTHER, {"FilesystemType": "exfat"}), self.assertRaisesRegex(self.op.OperatorError, "APFS"):
            self.nb.set_mirror(self.target)
        self.target.mkdir()
        (self.target / "照片").write_text("x")
        with self.assertRaisesRegex(self.op.OperatorError, "其他内容"):
            self.nb.set_mirror(self.target)
        self.assertFalse(self.nb.MIRROR_CONFIG.exists())

    def test_copies_once_links_unchanged_files_and_keeps_three(self):
        self.assertTrue(self.nb.set_mirror(self.target)["encrypted"])
        self.put("b1", b"one")
        for day in range(5):
            self.put(f"n{day}", b"new %d" % day)
            point = self.restore_point(f"{day:012x}")
            snap = self.nb.snapshot_attachments()["backupId"]
            self.assertEqual(self.nb.sync_mirror()["copied"], [point, snap])
            self.assertEqual(self.nb.sync_mirror(), {"status": "current"})
            self.later(days=1)
        self.assertEqual(len(self.names(self.target / "数据库")), 3)
        self.assertEqual(self.names(self.target / "附件"), self.names(self.nb.ATTACHMENT_ROOT))
        self.assertEqual(self.blob(self.target / "附件" / snap, "b1").stat().st_nlink, 3)
        self.nb.read_snapshot(self.target / "附件" / snap, self.target / "附件", full=True)

    def test_losing_the_local_backups_never_empties_the_other_disk(self):
        self.nb.set_mirror(self.target)
        self.put("b1", b"one")
        point, snap = self.restore_point(), self.nb.snapshot_attachments()["backupId"]
        self.nb.sync_mirror()
        shutil.rmtree(self.op.ARCHIVE_ROOT)
        shutil.rmtree(self.nb.ATTACHMENT_ROOT)
        self.assertEqual(self.nb.sync_mirror(), {"status": "current"})
        self.assertEqual((self.names(self.target / "数据库"), self.names(self.target / "附件")), ([point], [snap]))

    def test_an_extra_local_restore_point_is_not_copied_and_removed_every_hour(self):
        self.nb.set_mirror(self.target)
        made = []
        for day in range(4):  # a blocked local rotation leaves a fourth one
            made.append(self.restore_point(f"{day:012x}"))
            self.later(days=1)
        self.assertEqual(self.nb.sync_mirror()["copied"], made[1:])
        self.assertEqual(self.nb.sync_mirror(), {"status": "current"})

    def test_a_missing_or_exchanged_disk_is_never_written_to(self):
        self.nb.set_mirror(self.target)
        self.restore_point()
        with patch.dict(DISK_OTHER, {"VolumeUUID": "ANOTHER"}):
            self.assertEqual(self.nb.sync_mirror()["status"], "unavailable")
        (self.target / self.nb.MARKER_NAME).write_text('{"targetId":"x"}')
        with self.assertRaisesRegex(self.op.OperatorError, "标识不符"):
            self.nb.sync_mirror()
        self.assertEqual(self.names(self.target), [self.nb.MARKER_NAME])

    def test_a_bad_copy_is_removed_and_reported(self):
        self.nb.set_mirror(self.target)
        self.restore_point()
        real = self.nb.place

        def corrupt(source, target, previous=None):
            linked = real(source, target, previous)
            if target.name == self.op.DUMP_NAME:
                target.write_bytes(b"x" * target.stat().st_size)
            return linked
        with patch.object(self.nb, "place", corrupt), self.assertRaisesRegex(self.op.OperatorError, "SHA-256"):
            self.nb.sync_mirror()
        self.assertEqual(self.names(self.target / "数据库"), [])

    def test_a_broken_copy_is_replaced_from_the_valid_original(self):
        self.nb.set_mirror(self.target)
        self.put("b1", b"one")
        point, snap = self.restore_point(), self.nb.snapshot_attachments()["backupId"]
        self.nb.sync_mirror()
        (self.target / "数据库" / point / self.op.SIDECAR_NAME).unlink()
        (self.target / "附件" / snap / "manifest.json").write_text("{}")
        self.assertEqual(self.nb.sync_mirror()["copied"], [point, snap])
        self.assertEqual(self.nb.sync_mirror(), {"status": "current"})
        self.assertIn("mirror_invalid_replace", self.op.AUDIT_PATH.read_text())

    def test_a_repaired_attachment_is_copied_again(self):
        self.nb.set_mirror(self.target)
        self.put("b1", b"one")
        live = self.nb.R2_ROOT / "bucket/blobs/b1"
        live.write_bytes(b"0ne")
        self.assertIn("warning", self.nb.snapshot_attachments())
        self.nb.sync_mirror()
        live.write_bytes(b"one")
        self.later(days=1)
        snap = self.nb.snapshot_attachments()
        self.assertNotIn("warning", snap)
        self.nb.sync_mirror()
        self.assertEqual(self.blob(self.target / "附件" / snap["backupId"], "b1").read_bytes(), b"one")


class ScheduleTests(NightlyCase):
    def test_plist_checks_hourly_from_the_running_copy(self):
        plist = plistlib.loads(self.nb.schedule_plist())
        self.assertEqual(plist["Label"], "com.teruisi.mac-nightly-backup")
        self.assertEqual(plist["ProgramArguments"], [str(self.tree.app / ".runtime/mac-pg-runtime/venv/bin/python"),
                                                     str(HERE / "mac_nightly_backup.py"), "run"])
        self.assertEqual(plist["StartCalendarInterval"], {"Minute": 15})
        self.assertNotIn("RunAtLoad", plist)
        self.assertEqual(plist["StandardErrorPath"],
                         str(self.tree.app / ".runtime/mac-pg-runtime/logs/launchd-nightly-backup.stderr.log"))


class ProtectedRetentionAndSecretsTests(NightlyCase):
    def _write_protected(self, point_names):
        self.op.STATE_DIR.mkdir(parents=True, exist_ok=True)
        items = []
        for name in point_names:
            folder = self.op.ARCHIVE_ROOT / name
            sha = self.op.sha256_file(folder / self.op.MANIFEST_NAME)
            items.append({"backupDirectory": str(folder), "manifestSha256": sha})
        self.op.PROTECTED_PATH.write_text(json.dumps({"protected": items}), encoding="utf-8")

    def _populate_runtime_secrets(self):
        secret_values = {
            "app_dev_vars": b"TERUISI_DJANGO_INTERNAL_SECRET=super-secret-internal-token-999\n",
            "pg_admin_secret": b"pg-admin-pass-secret-777\n",
            "pg_service_roles": json.dumps({"teruisi_sales_reader": "role-pass-888"}).encode("utf-8"),
            "dws_bridge_secret": b"dws-bridge-hmac-secret-666\n",
            "staff_entry_env": b"TERUISI_DJANGO_STAFF_SECRET=staff-secret-555\n",
        }
        slot_paths = dict(self.op.runtime_secret_slots())
        for slot, payload in secret_values.items():
            path = slot_paths[slot]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            path.chmod(0o600)
        # Symlink slot must be skipped safely
        symlink_slot = slot_paths["ai_browser_secret"]
        symlink_slot.parent.mkdir(parents=True, exist_ok=True)
        target_outside = self.root / "outside.txt"
        target_outside.write_text("do-not-capture", encoding="utf-8")
        symlink_slot.symlink_to(target_outside)
        return secret_values

    def test_protected_and_rolling_restore_points_are_counted_separately_locally_and_on_mirror(self):
        target = self.disk / "备份"
        self.nb.set_mirror(target)
        # 2 older protected points + 4 newer unprotected daily points
        protected_names = []
        for idx in range(2):
            protected_names.append(self.restore_point(f"aa{idx:010x}"))
            self.later(days=1)
        self._write_protected(protected_names)

        rolling_names = []
        for idx in range(4):
            rolling_names.append(self.restore_point(f"bb{idx:010x}"))
            self.later(days=1)

        # Mirror before local rotation: keeps 2 protected + 3 newest rolling = 5
        expected_five = sorted(protected_names + rolling_names[1:])
        self.assertEqual(self.nb.kept_restore_points(set(protected_names + rolling_names)), set(expected_five))
        mirror_res = self.nb.sync_mirror()
        self.assertEqual(sorted(mirror_res["copied"]), expected_five)
        self.assertEqual(self.names(target / "数据库"), expected_five)
        self.assertEqual(self.nb.sync_mirror(), {"status": "current"})

        # Local retention: also keeps 2 protected + 3 newest rolling = 5, removes only oldest rolling
        ret = self.op.retention(self.op.ARCHIVE_ROOT / rolling_names[-1])
        self.assertEqual(ret["status"], "completed")
        self.assertEqual([Path(d).name for d in ret["kept"]], expected_five)
        self.assertEqual([Path(r["backupDirectory"]).name for r in ret["removed"]], [rolling_names[0]])
        self.assertEqual(self.names(self.op.ARCHIVE_ROOT), expected_five)

        # v1 three-file contract and full read_archive remain 100% intact
        self.assertEqual(self.op.EXPECTED_FILES, {
            "teruisi-sales.dump", "backup-manifest.json", "backup-manifest.json.sha256",
        })
        for name in expected_five:
            folder = self.op.ARCHIVE_ROOT / name
            self.assertEqual(set(self.names(folder)), self.op.EXPECTED_FILES)
            self.op.read_archive(folder, full=True)

    def test_runtime_secrets_archive_roundtrip_hmac_tamper_permissions_and_mirror_isolation(self):
        secret_values = self._populate_runtime_secrets()
        target = self.disk / "备份"
        self.nb.set_mirror(target)

        made = []
        for idx in range(4):
            bid = self.restore_point(f"cc{idx:010x}")
            summary = self.op.archive_runtime_secrets(bid)
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["itemCount"], len(secret_values))
            self.assertEqual(len(summary["sha256"]), 64)
            made.append(bid)
            self.later(days=1)

        # Key and ciphertext files strictly 0600; directory 0700
        self.assertEqual(self.op.SECRETS_KEY_PATH.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.op.SECRETS_ARCHIVE_ROOT.stat().st_mode & 0o777, 0o700)
        latest_enc = self.op.SECRETS_ARCHIVE_ROOT / f"secrets-{made[-1]}.enc"
        self.assertEqual(latest_enc.stat().st_mode & 0o777, 0o600)

        # Plaintext secrets never appear on disk in the encrypted envelope or audit log
        raw_enc_text = latest_enc.read_text(encoding="utf-8")
        audit_text = self.op.AUDIT_PATH.read_text(encoding="utf-8")
        for secret_bytes in secret_values.values():
            token = secret_bytes.decode("utf-8").strip().split("=")[-1]
            self.assertNotIn(token, raw_enc_text)
            self.assertNotIn(token, audit_text)
        self.assertNotIn(str(self.op.PG_ROOT), raw_enc_text)
        self.assertNotIn(str(self.op.PG_ROOT), audit_text)
        self.assertNotIn(".dev.vars", raw_enc_text)

        # Roundtrip decrypt matches original bytes and skipped the symlink slot
        decrypted = self.op.decrypt_runtime_secrets_archive(latest_enc)
        self.assertEqual(decrypted["backupId"], made[-1])
        self.assertEqual(decrypted["items"], secret_values)
        self.assertNotIn("ai_browser_secret", decrypted["items"])

        # Tampering ciphertext or envelope metadata fails HMAC verification before decryption
        tampered_cipher = self.root / "tampered-cipher.enc"
        env_obj = json.loads(raw_enc_text)
        env_obj["ciphertextBase64"] = "AAAA" + env_obj["ciphertextBase64"][4:]
        tampered_cipher.write_text(json.dumps(env_obj), encoding="utf-8")
        with self.assertRaisesRegex(self.op.OperatorError, "HMAC"):
            self.op.decrypt_runtime_secrets_archive(tampered_cipher)

        tampered_meta = self.root / "tampered-meta.enc"
        env_meta = json.loads(raw_enc_text)
        env_meta["itemCount"] = 99
        tampered_meta.write_text(json.dumps(env_meta), encoding="utf-8")
        with self.assertRaisesRegex(self.op.OperatorError, "HMAC"):
            self.op.decrypt_runtime_secrets_archive(tampered_meta)

        # Mirror syncs ONLY .enc (0600) for kept restore points and NEVER copies the master key
        res = self.nb.sync_mirror()
        self.assertEqual(res["status"], "completed")
        self.assertEqual(sorted(res["copied"]), made[1:])
        self.assertEqual(sorted(res["copiedSecrets"]), made[1:])
        mirror_secrets_dir = target / "运行密钥"
        self.assertEqual(mirror_secrets_dir.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.names(mirror_secrets_dir), [f"secrets-{bid}.enc" for bid in made[1:]])
        for enc_file in mirror_secrets_dir.iterdir():
            self.assertEqual(enc_file.stat().st_mode & 0o777, 0o600)
        # Master key must never exist in mirror or STATE_DIR
        self.assertEqual(list(target.rglob("*.key")), [])
        self.assertEqual(list(self.op.STATE_DIR.rglob("*.key")), [])
        # Second sync is current
        self.assertEqual(self.nb.sync_mirror(), {"status": "current"})

        # Local retention rotates old .enc alongside old restore points
        ret = self.op.retention(self.op.ARCHIVE_ROOT / made[-1])
        self.assertEqual(ret["removedSecrets"], [made[0]])
        self.assertEqual(self.names(self.op.SECRETS_ARCHIVE_ROOT), [f"secrets-{bid}.enc" for bid in made[1:]])

    def test_backup_locked_publishes_v1_archive_and_sanitized_secrets_receipt(self):
        secret_values = self._populate_runtime_secrets()
        self.op.LAYOUT.runtime_dir.mkdir(parents=True, exist_ok=True)
        for tool in (
            self.op.EVIDENCE_TOOL, self.op.NO_KEY_MODULE,
            self.op.PG_BIN / "pg_dump", self.op.PG_BIN / "pg_restore",
        ):
            tool.parent.mkdir(parents=True, exist_ok=True)
            tool.write_text("#!/bin/sh\n", encoding="utf-8")

        def fake_dump(output: Path):
            output.write_bytes(b"PGDMP-synthetic-backup-bytes")
            return {
                "snapshotIdSha256": "a" * 64,
                "evidence": {"contentSha256": "b" * 64},
                "macProfile": {"profile": "mac-restored-catalog-v1"},
            }

        with patch.object(self.op, "postgres_identity", return_value={"listenerPid": 123, "port": 55432, "database": "teruisi_sales"}), \
                patch.object(self.op, "run_helper", return_value={"status": "completed", "databaseBytes": 1024}), \
                patch.object(self.op, "free_bytes", return_value=20 * (1 << 30)), \
                patch.object(self.op, "consistent_dump", side_effect=fake_dump):
            receipt = self.op._backup_locked(True)

        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["secretsArchive"]["status"], "completed")
        self.assertEqual(receipt["secretsArchive"]["itemCount"], len(secret_values))
        backup_dir = Path(receipt["backupDirectory"])
        # ARCHIVE_ROOT has ONLY the daily-* directory, and it has ONLY the 3 v1 files
        self.assertEqual(self.names(self.op.ARCHIVE_ROOT), [receipt["backupId"]])
        self.assertEqual(set(self.names(backup_dir)), self.op.EXPECTED_FILES)
        # No plaintext secret or sensitive secret path in manifest, audit, or receipt
        manifest_text = (backup_dir / self.op.MANIFEST_NAME).read_text(encoding="utf-8")
        audit_text = self.op.AUDIT_PATH.read_text(encoding="utf-8")
        receipt_text = json.dumps(receipt, ensure_ascii=False)
        for blob in (manifest_text, audit_text, receipt_text):
            for secret_bytes in secret_values.values():
                token = secret_bytes.decode("utf-8").strip().split("=")[-1]
                self.assertNotIn(token, blob)
            self.assertNotIn("pg_admin.secret", blob)
            self.assertNotIn("service_roles.secret.json", blob)
            self.assertNotIn("backup_secrets_archive.key", blob)


class DingTalkAlertTests(NightlyCase):
    def setUp(self):
        super().setUp()
        # Create fake executable dws binary under local_bin_dir
        self.fake_dws = self.nb.LAYOUT.local_bin_dir / "dws"
        self.fake_dws.parent.mkdir(parents=True, exist_ok=True)
        self.fake_dws.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_dws.chmod(0o755)
        # Configure valid dingtalk-ask.json profile
        (self.nb.LAYOUT.pg_root / "dingtalk-ask.json").write_text(
            json.dumps({"corpId": "dingcorp123", "profile": "dingcorp123:user456"}),
            encoding="utf-8",
        )
        # Write decoy weekly-groups.json to prove notify_dingtalk NEVER reads it
        (self.nb.LAYOUT.support_dir / "weekly-groups.json").write_text(
            json.dumps(["生产大群", "老板群"]),
            encoding="utf-8",
        )

    def _mock_dws(self, *, groups=None, bots=None, group_bots=None, send_resp=None):
        calls = []
        groups = groups if groups is not None else [{"title": "测试群聊", "openConversationId": "cid-test-001"}]
        bots = bots if bots is not None else [{"robotName": "志高助手", "robotCode": "bot-zhigao-001"}]
        group_bots = group_bots if group_bots is not None else [{"robotName": "志高助手", "robotCode": "bot-zhigao-001"}]
        send_resp = send_resp if send_resp is not None else {
            "success": True,
            "result": {"processQueryKey": "pqk-12345"},
        }

        def fake_run(cmd, *args, **kwargs):
            calls.append((list(cmd), kwargs))
            if cmd[1:3] == ["chat", "search"]:
                payload = {"success": True, "result": {"groups": groups, "hasMore": False}}
            elif cmd[1:4] == ["chat", "bot", "search"]:
                payload = {"success": True, "result": {"bots": bots, "hasMore": False}}
            elif cmd[1:4] == ["chat", "group", "bots"]:
                payload = {"success": True, "result": {"bots": group_bots}}
            elif cmd[1:3] == ["chat", "+messages-send"]:
                payload = send_resp
            else:
                raise AssertionError(f"Unexpected dws invocation: {cmd}")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload, ensure_ascii=False), stderr="")

        return calls, fake_run

    def test_sanitize_alert_text_strips_dsn_credentials_bearer_jwt_and_space_paren_paths(self):
        fake_user_home_path = "/" + "Users" + "/alice/Library/Application Support/TeruisiMac/pg_admin.secret"
        spaced_support = str(self.nb.LAYOUT.support_dir) + "/Application Support (1)/audit.jsonl"
        jwt_sample = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0MTIzNDUifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
        raw = (
            f"数据库失败 postgresql://postgres:s3cr3t@127.0.0.1:55432/teruisi_sales "
            f"path={fake_user_home_path} {spaced_support}，/Volumes/Backup Disk (1)/备份（测试）/daily-1 "
            f"~/运营管理系统业务数据/daily-1 PGPASSWORD=pg_secret_val "
            f"TERUISI_DJANGO_INTERNAL_SECRET=internal_val_999 "
            f"Authorization: Bearer {jwt_sample} Bearer raw_bearer_xyz "
            f"https://internal.example.invalid/hook " + ("长" * 500)
        )
        sanitized = self.nb.sanitize_alert_text(raw)
        self.assertTrue(sanitized.startswith("【智能管理系统 · 夜间备份告警】\n时间：2026-12-22 22:15:05（上海）\n原因："))
        self.assertLessEqual(len(sanitized), 400)
        for forbidden in (
            "postgresql://", "s3cr3t", "pg_admin.secret", "Application Support",
            "Backup Disk", "pg_secret_val", "internal_val_999", "eyJhbGci",
            "raw_bearer_xyz", "https://internal.example.invalid", "alice",
        ):
            self.assertNotIn(forbidden, sanitized)

        # assert_no_links must not embed full absolute host path in OperatorError message
        link_path = self.root / "bad-link"
        link_path.symlink_to(self.disk)
        with self.assertRaises(self.op.OperatorError) as raised:
            self.op.assert_no_links(link_path)
        self.assertNotIn(str(self.root), str(raised.exception))

    def test_notify_dingtalk_resolves_hardlocked_test_group_and_zhigao_bot_single_send(self):
        calls, fake_run = self._mock_dws(send_resp={
            "success": True,
            "errorCode": "0",
            "result": {"processQueryKey": "pqk-12345"},
        })
        with patch.object(self.nb.subprocess, "run", side_effect=fake_run):
            res = self._real_notify_dingtalk("数据库备份未完成：磁盘空间不足")
        self.assertEqual(res, {"status": "sent"})
        self.assertEqual(len(calls), 4)
        # Verify group search targets hard-locked "测试群聊" (never weekly-groups.json)
        self.assertIn("测试群聊", calls[0][0])
        self.assertNotIn("生产大群", str(calls))
        # Verify bot search targets hard-locked "志高助手"
        self.assertIn("志高助手", calls[1][0])
        # Verify group bots check uses resolved group id
        self.assertEqual(calls[2][0][1:5], ["chat", "group", "bots", "--group"])
        self.assertEqual(calls[2][0][5], "cid-test-001")
        # Verify single send uses --group (NOT --groups), profile, timeout=20, and full PATH
        send_cmd, send_kw = calls[3]
        self.assertEqual(send_cmd[1:5], ["chat", "+messages-send", "--as", "bot"])
        self.assertIn("--profile", send_cmd)
        self.assertIn("dingcorp123:user456", send_cmd)
        self.assertIn("--robot-code", send_cmd)
        self.assertIn("bot-zhigao-001", send_cmd)
        self.assertIn("--group", send_cmd)
        self.assertNotIn("--groups", send_cmd)
        self.assertIn("cid-test-001", send_cmd)
        self.assertIn("--yes", send_cmd)
        self.assertIn("--format", send_cmd)
        self.assertEqual(send_kw["timeout"], 20)
        path_parts = send_kw["env"]["PATH"].split(":")
        for expected_dir in (
            str(self.nb.LAYOUT.local_bin_dir),
            str(self.nb.LAYOUT.node_bin_dir),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ):
            self.assertIn(expected_dir, path_parts)

    def test_notify_dingtalk_batch_write_v1_receipts_and_homebrew_dws_discovery(self):
        # im.batch-write.v1 success receipt accepted
        calls, fake_run = self._mock_dws(send_resp={
            "ok": True,
            "schema": "im.batch-write.v1",
            "result": {"requestedCount": 1, "succeededCount": 1, "failedCount": 0, "failures": []},
        })
        with patch.object(self.nb.subprocess, "run", side_effect=fake_run):
            self.assertEqual(self._real_notify_dingtalk("备份告警"), {"status": "sent"})

        # im.batch-write.v1 failedCount=1 / failures non-empty rejected
        for bad_batch in (
            {"ok": True, "result": {"requestedCount": 1, "succeededCount": 0, "failedCount": 1, "failures": [{"group": "cid"}]}},
            {"ok": True, "result": {"requestedCount": 1, "succeededCount": 0, "failedCount": 0, "failures": []}},
        ):
            calls, fake_run = self._mock_dws(send_resp=bad_batch)
            with patch.object(self.nb.subprocess, "run", side_effect=fake_run):
                res = self._real_notify_dingtalk("备份告警")
            self.assertEqual(res, {"status": "failed", "reason": "send_receipt_invalid"})

        # Under minimal launchd PATH, falls back to /opt/homebrew/bin/dws (and honors TERUISI_DWS_BIN)
        self.fake_dws.unlink()
        orig_is_file = Path.is_file
        orig_access = os.access
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin", "TERUISI_DWS_BIN": ""}, clear=False), \
                patch.object(Path, "is_file", side_effect=lambda p: True if str(p) == "/opt/homebrew/bin/dws" else orig_is_file(p), autospec=True), \
                patch.object(os, "access", side_effect=lambda p, m: True if str(p) == "/opt/homebrew/bin/dws" else orig_access(p, m)), \
                patch.object(self.nb.shutil, "which", return_value=None):
            self.assertEqual(self.nb._resolve_dws_bin(), "/opt/homebrew/bin/dws")

    def test_notify_dingtalk_fails_closed_on_missing_ambiguous_truncated_or_bad_receipt(self):
        cases = [
            ("group_missing", dict(groups=[]), "group_not_found", 1),
            ("group_ambiguous", dict(groups=[
                {"title": "测试群聊", "openConversationId": "cid-1"},
                {"title": "测试群聊", "openConversationId": "cid-2"},
            ]), "group_ambiguous", 1),
            ("robot_missing", dict(bots=[]), "robot_not_found", 2),
            ("robot_ambiguous", dict(bots=[
                {"robotName": "志高助手", "robotCode": "b1"},
                {"robotName": "志高助手", "robotCode": "b2"},
            ]), "robot_ambiguous", 2),
            ("robot_not_in_group", dict(group_bots=[{"robotName": "其他机器人", "robotCode": "other"}]), "robot_not_in_group", 3),
            ("bad_receipt_empty", dict(send_resp={"result": {}}), "send_receipt_invalid", 4),
            ("bad_receipt_error_code", dict(send_resp={"success": True, "errorCode": "500"}), "dws_error_response", 4),
        ]
        for label, overrides, expected_reason, expected_calls in cases:
            with self.subTest(case=label):
                calls, fake_run = self._mock_dws(**overrides)
                with patch.object(self.nb.subprocess, "run", side_effect=fake_run):
                    res = self._real_notify_dingtalk("外置盘已超过 3 天没有接入")
                self.assertEqual(res["status"], "failed")
                self.assertEqual(res["reason"], expected_reason)
                self.assertEqual(len(calls), expected_calls)

        # 5-page pagination still hasMore=True -> fail-closed truncated, never sends
        for target_kind, expected_reason in (("group", "group_search_truncated"), ("robot", "robot_search_truncated")):
            with self.subTest(truncated=target_kind):
                page_counter = [0]
                send_called = [False]

                def truncated_run(cmd, *args, **kwargs):
                    page_counter[0] += 1
                    if cmd[1:3] == ["chat", "search"]:
                        if target_kind == "group":
                            payload = {"success": True, "result": {
                                "groups": [{"title": "测试群聊", "openConversationId": "cid-1"}] if page_counter[0] == 1 else [],
                                "hasMore": True, "nextCursor": str(page_counter[0]),
                            }}
                        else:
                            payload = {"success": True, "result": {
                                "groups": [{"title": "测试群聊", "openConversationId": "cid-1"}],
                                "hasMore": False,
                            }}
                    elif cmd[1:4] == ["chat", "bot", "search"]:
                        payload = {"success": True, "result": {
                            "bots": [{"robotName": "志高助手", "robotCode": "b1"}] if page_counter[0] == 2 else [],
                            "hasMore": True,
                        }}
                    elif cmd[1:3] == ["chat", "+messages-send"]:
                        send_called[0] = True
                        payload = {"success": True}
                    else:
                        payload = {"success": True, "result": {"bots": []}}
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload, ensure_ascii=False), stderr="")

                with patch.object(self.nb.subprocess, "run", side_effect=truncated_run):
                    res = self._real_notify_dingtalk("分页截断测试")
                self.assertEqual(res, {"status": "failed", "reason": expected_reason})
                self.assertFalse(send_called[0])

    def test_database_step_surfaces_secrets_archive_failure_as_warning_and_triggers_alert(self):
        slot = self.nb.latest_slot(self.clock)
        fake_backup_receipt = {
            "status": "completed",
            "backupId": "daily-20261222T141505Z-111111111111",
            "dumpSizeBytes": 4096,
            "retention": {"status": "completed"},
            "secretsArchive": {"status": "failed", "phase": "secrets_archive", "reason": "运行密钥加密失败"},
        }
        with patch.object(self.op, "action_backup", return_value=fake_backup_receipt):
            step = self.nb.database_step(slot)
        self.assertEqual(step["status"], "completed")
        self.assertEqual(step["secretsArchive"], {"status": "failed", "itemCount": 0})
        self.assertIn("运行密钥加密归档异常", step["warning"])
        state, text = self.nb.update_state({}, slot, {"database": step}, self.clock)
        self.assertIsNotNone(text)
        self.assertIn("运行密钥加密归档异常", text)

    def test_action_run_triggers_dingtalk_on_backup_failure_and_mirror_overdue_and_preserves_exit_code_1(self):
        # Backup failure triggers alert on 2nd check; even if notify and notify_dingtalk both raise,
        # action_run stays failed and main() exits with code 1.
        slot = self.nb.latest_slot(self.clock)
        self.nb.write_json(self.nb.STATE_PATH, {
            "slot": slot.isoformat(),
            "incompleteChecks": 1,
            "notified": [],
        })
        failed_steps = {
            "database": {"status": "failed", "phase": "capacity", "reason": "磁盘空间不足"},
            "attachments": {"status": "current"},
            "mirror": {"status": "not_configured"},
        }
        with patch.object(self.nb.subprocess, "Popen"), \
                patch.object(self.nb, "run_steps", return_value=failed_steps), \
                patch.object(self.nb, "notify", side_effect=RuntimeError("osascript boom")), \
                patch.object(self.nb, "notify_dingtalk", side_effect=RuntimeError("dws boom")) as dt_alert, \
                patch.object(sys, "argv", ["mac_nightly_backup.py", "run"]), \
                patch.object(sys, "stdout", new=io.StringIO()) as out:
            exit_code = self.nb.main()
        self.assertEqual(exit_code, 1)
        dt_alert.assert_called_once()
        self.assertIn("数据库备份未完成", dt_alert.call_args.args[0])
        output = json.loads(out.getvalue())
        self.assertEqual(output["status"], "failed")

        # External disk overdue (>3 days) triggers DingTalk alert with real notify_dingtalk
        self.nb.write_json(self.nb.STATE_PATH, {
            "slot": slot.isoformat(),
            "incompleteChecks": 0,
            "notified": [],
            "lastMirrorAt": (self.clock - dt.timedelta(days=4)).isoformat(),
        })
        overdue_steps = {
            "database": {"status": "current"},
            "attachments": {"status": "current"},
            "mirror": {"status": "unavailable", "reason": "外置盘未接入"},
        }
        calls, fake_run = self._mock_dws()
        with patch.object(self.nb.subprocess, "Popen"), \
                patch.object(self.nb, "run_steps", return_value=overdue_steps), \
                patch.object(self.nb, "notify_dingtalk", side_effect=self._real_notify_dingtalk), \
                patch.object(self.nb.subprocess, "run", side_effect=fake_run):
            run_res = self.nb.action_run()
        self.assertEqual(run_res["status"], "completed")
        self.assertEqual(len(calls), 4)
        self.assertIn("外置盘已超过 3 天没有接入", calls[3][0][calls[3][0].index("--text") + 1])


if __name__ == "__main__":
    unittest.main()
