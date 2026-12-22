"""Offline tests for mac_nightly_backup.py: synthetic stores in a temporary folder, no PostgreSQL,
launchd, diskutil or notification; the second disk is an ordinary folder."""
from contextlib import closing
import datetime as dt
import fcntl
import hashlib
import json
from pathlib import Path
import plistlib
import shutil
import sqlite3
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
        for target, value in ((self.nb, {"volume": self.volume, "notify": lambda text: self.shown.append(text)}),
                              (self.op, {"pg_restore_list": lambda path: 42})):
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


if __name__ == "__main__":
    unittest.main()
