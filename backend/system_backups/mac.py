"""Mac operator adapter. All requests use the existing admin and job ledger."""
import fcntl
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from .storage import (BACKUP_ID, SHA, BackupError, BackupStore, archive_metadata,
                      atomic_json, checked, identifier, read_json)


class MacBackupStore(BackupStore):
    def __init__(self, runtime):
        super().__init__(runtime, Path.home() / "运营管理系统业务数据")
        self.state = Path(os.environ["TERUISI_MAC_SUPPORT_DIR"]) / "backup-state"
        self.protected = self.state / "protected.json"

    def policy(self):
        checked(self.protected, missing=True)
        items = read_json(self.protected).get("protected") if self.protected.exists() else []
        if not isinstance(items, list) or len(items) > 2:
            raise BackupError("Mac 保护策略无效")
        pins = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("backupDirectory"), str):
                raise BackupError("保护项格式无效")
            directory = Path(item["backupDirectory"])
            key = identifier(directory.name, BACKUP_ID)
            sha = identifier(item.get("manifestSha256"), SHA)
            if (directory != self.archive / key or key in pins
                    or archive_metadata(directory)["manifestSha256"] != sha):
                raise BackupError("受保护恢复点与清单不一致")
            pins[key] = {"backupId": key, "manifestSha256": sha}
        return {"pins": list(pins.values())}

    def status(self, actor=None):
        value = super().status(actor)
        value.pop("releaseRetentionDays", None)
        return {**value, "platform": "mac", "supportsRehearsal": False}

    def submit(self, actor, payload):
        if payload.get("action") in ("rehearse", "retention"):
            raise BackupError("Mac 仅随新备份轮换，隔离恢复须单独安排")
        return super().submit(actor, payload)

    @contextmanager
    def operator_lock(self):
        # Only the detached worker imports the CLI, which sets a private umask.
        sys.path.insert(0, str(self.runtime.parents[1] / "tools/mac/stack"))
        import mac_postgres_backup as op
        if (op.LAYOUT.runtime_dir != self.runtime or op.STATE_DIR != self.state
                or op.ARCHIVE_ROOT != self.archive):
            raise BackupError("Mac 备份路径与运行环境不一致")
        self.op = op
        checked(self.state, missing=True).mkdir(mode=0o700, parents=True, exist_ok=True)
        with checked(op.LOCK_PATH, missing=True).open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BackupError("备份工具正在运行", "busy", 409) from None
            yield

    def invoke(self, store, job_id, action, directory=None, sha=None, **kwargs):
        op = self.op
        if action == "Backup":
            try:
                result = op.action_backup(True)
            except op.OperatorError as exc:
                if exc.phase == "lock":
                    raise BackupError("正在发布，请稍后备份", "busy", 409) from None
                raise BackupError("备份未确认，请核查本机备份日志", "unknown", 409) from None
            except Exception:
                raise BackupError("备份未确认，请核查本机备份日志", "unknown", 409) from None
            return {"backupId": result["backupId"], "completedAt": result["completedAt"],
                    "manifestSha256": result["manifestSha256"],
                    "retention": {"status": result["retention"]["status"]}}
        if action not in ("Verify", "Protect", "Unprotect") or directory is None:
            raise BackupError("不支持的备份操作")
        if directory.parent == self.imports and action == "Verify":
            meta = archive_metadata(directory)
            if meta["manifestSha256"] != sha or directory.name != meta["backupId"]:
                raise BackupError("导入归档校验未通过")
            op.read_archive(directory, approved_sha=sha, full=True, imported=True)
            return {}
        if directory.parent != self.archive:
            raise BackupError("不是本机归档恢复点")
        op.read_archive(directory, approved_sha=sha, full=True)
        if action == "Verify":
            return {}
        self.policy()
        current = op.load_protected()
        pins = [p for p in current if p["backupDirectory"] != str(directory)]
        if action == "Protect":
            pins.append({"backupDirectory": str(directory), "manifestSha256": sha})
        if len(pins) > op.MAX_PROTECTED:
            raise BackupError("最多保护两个恢复点")
        atomic_json(self.protected, {"protected": pins})
        return {}
