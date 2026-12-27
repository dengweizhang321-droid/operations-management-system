"""Read-only comparison of DingTalk bot JSON bindings vs access_control accounts.

Never modifies the config file or the database. Masks staffId to its last 4 chars.
"""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from access_control.models import AppUser, LoginIdentity
from access_control.policy import scope_covers
from access_control.staff_login import mask_staff_id

LOCAL_ADMIN_EMAIL = "local-admin@teruisi.local"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _list_local_admin_schedules() -> list[dict[str, Any]]:
    try:
        from ai_assistant.dingtalk_models import AiDingTalkSchedule
        rows = AiDingTalkSchedule.objects.filter(owner_email=LOCAL_ADMIN_EMAIL).order_by("id")
        return [
            {
                "id": str(row.id),
                "name": getattr(row, "name", "") or "",
                "enabled": bool(getattr(row, "enabled", False)),
                "ownerEmail": LOCAL_ADMIN_EMAIL,
            }
            for row in rows
        ]
    except Exception:
        return []


def audit_bindings(config: dict[str, Any]) -> dict[str, Any]:
    bindings = list(config.get("bindings") or [])
    corp_id = str(config.get("corpId") or "")

    by_staff: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_email: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in bindings:
        by_staff[str(item.get("senderId") or "")].append(item)
        by_email[str(item.get("ownerEmail") or "").lower()].append(item)

    users = {u.email.lower(): u for u in AppUser.objects.all()}
    identities_by_user = {i.user_id.lower(): i for i in LoginIdentity.objects.filter(corp_id=corp_id)}
    identities_by_staff = {i.staff_id: i for i in LoginIdentity.objects.filter(corp_id=corp_id)}

    items: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    for item in bindings:
        sender = str(item.get("senderId") or "")
        email = str(item.get("ownerEmail") or "").lower()
        file_role = str(item.get("role") or "")
        file_scope = item.get("scope")
        masked = mask_staff_id(sender)
        issues: list[str] = []
        notes: list[str] = []

        if email == LOCAL_ADMIN_EMAIL:
            issues.append("local_admin_binding")
            notes.append("不能直接登记 local-admin@teruisi.local，需为本人新建真实管理员账号")

        if len(by_staff[sender]) > 1 or len(by_email[email]) > 1:
            issues.append("duplicate_binding")
            notes.append("同一工号对应多个账号，或同一账号对应多个工号")

        existing_id = identities_by_staff.get(sender)
        if existing_id and existing_id.user_id.lower() != email:
            issues.append("duplicate_binding")
            notes.append(f"工号在权限设置里已绑定另一账号 {existing_id.user_id}")
        existing_user_id = identities_by_user.get(email)
        if existing_user_id and existing_user_id.staff_id != sender:
            issues.append("duplicate_binding")
            notes.append("账号在权限设置里已绑定另一工号")

        user = users.get(email)
        if email != LOCAL_ADMIN_EMAIL:
            if user is None:
                issues.append("missing_account")
                notes.append("账号不在权限设置里，需决定登记或不再授权")
            else:
                if user.status != "active":
                    issues.append("disabled_account")
                    notes.append("账号已停用，确认不搬")
                if user.role_id != file_role:
                    issues.append("role_mismatch")
                    notes.append(f"角色不同：配置文件={file_role}，权限设置={user.role_id}")
                acct_scope = user.scope
                if _canonical(acct_scope) != _canonical(file_scope):
                    acct_covers_file = scope_covers(acct_scope, file_scope)
                    file_covers_acct = scope_covers(file_scope, acct_scope)
                    if acct_covers_file and not file_covers_acct:
                        issues.append("scope_narrower_in_file")
                        notes.append("警告：配置文件范围比账号小，搬完后该人看到的范围会变大")
                    else:
                        issues.append("scope_wider_or_incomparable")
                        notes.append("配置文件范围比账号大或互不包含")

        issues = list(dict.fromkeys(issues))
        entry = {
            "staffIdMasked": masked,
            "ownerEmail": email,
            "fileRole": file_role,
            "accountRole": user.role_id if user else None,
            "accountStatus": user.status if user else None,
            "fileScope": file_scope,
            "accountScope": user.scope if user else None,
            "status": "ready" if not issues else "needs_decision",
            "issues": issues,
            "notes": notes,
        }
        items.append(entry)
        if issues:
            discrepancies.append(entry)

    local_admin_schedules = _list_local_admin_schedules()
    snapshot = {
        "corpId": corp_id,
        "items": [
            {
                "staffIdMasked": e["staffIdMasked"],
                "ownerEmail": e["ownerEmail"],
                "fileRole": e["fileRole"],
                "accountRole": e["accountRole"],
                "accountStatus": e["accountStatus"],
                "fileScope": e["fileScope"],
                "accountScope": e["accountScope"],
                "issues": e["issues"],
            }
            for e in items
        ],
        "localAdminSchedules": local_admin_schedules,
    }
    snapshot_hash = hashlib.sha256(_canonical(snapshot).encode("utf-8")).hexdigest()
    return {
        "readOnly": True,
        "snapshotHash": snapshot_hash,
        "totalBindings": len(items),
        "readyCount": sum(1 for e in items if e["status"] == "ready"),
        "discrepancyCount": len(discrepancies),
        "items": items,
        "discrepancies": discrepancies,
        "localAdminSchedules": local_admin_schedules,
    }


def verify_switch_preconditions(report: dict[str, Any], *, confirm_hash: str, confirmations: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if confirm_hash != report["snapshotHash"]:
        errors.append("快照哈希不一致：确认后配置文件或权限设置已发生变化，拒绝切换")
    for entry in report["discrepancies"]:
        key = f"{entry['ownerEmail']}|{entry['staffIdMasked']}"
        if key not in confirmations or not confirmations[key]:
            errors.append(f"存在未确认的不一致：{entry['ownerEmail']} ({entry['staffIdMasked']}) {entry['issues']}")
    return errors


class Command(BaseCommand):
    help = "只读核对钉钉机器人配置文件 bindings 与权限设置账号（不改文件、不改库）"

    def add_arguments(self, parser):
        parser.add_argument("--config", required=True, help="机器人 JSON 配置文件路径")
        parser.add_argument("--confirm-hash", default="", help="切换前核对的确认快照哈希")
        parser.add_argument("--confirmations", default="", help="人工确认记录 JSON 文件路径")

    def handle(self, *args, **options):
        config_path = Path(options["config"])
        if not config_path.is_file():
            raise CommandError("配置文件不存在")
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        report = audit_bindings(config)
        if options["confirm_hash"] or options["confirmations"]:
            confirmations: dict[str, Any] = {}
            if options["confirmations"]:
                confirmations = json.loads(Path(options["confirmations"]).read_text(encoding="utf-8"))
            errors = verify_switch_preconditions(report, confirm_hash=options["confirm_hash"], confirmations=confirmations)
            report["switchAllowed"] = not errors
            report["switchErrors"] = errors
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
            if errors:
                raise CommandError("切换前核对未通过：" + "；".join(errors))
            return
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
