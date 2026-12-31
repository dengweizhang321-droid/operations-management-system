"""提交审批要用的备货表读写：读回整行、附图、两列标记、审批链接、运行流程。

读不出来的值一律报错，不当成空：当成空会覆盖别人填的内容，或把发过的审批再发一次。
上传地址和凭证只在内存里用，不写日志、不入库。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import urllib.error
import urllib.request

from django.db import transaction
from django.utils import timezone

from .dingtalk_sync import DingTalkReplenishmentGateway, _configuration_path, _data
from .errors import InventoryApiError
from .models import ReplenishmentPlanItem
from .revisions import bump_revision, revision_value
from .write_requests import lock_active_authority


APPROVAL_FIELDS = ("recordNo", "approvalStatus", "approvalUrl", "attachments")
UPLOAD_TIMEOUT_SECONDS = 60
RECORD_NO_RE = re.compile(r"备货\d+")
logger = logging.getLogger(__name__)


def _unavailable(message: str, *, status: int = 503) -> InventoryApiError:
    return InventoryApiError(message, code="service_unavailable" if status == 503 else "conflict", status=status)


class FlowRejected(InventoryApiError):
    """钉钉明确说这一行没有发起。别的报错都不能当成没发起。"""


class RowChanged(InventoryApiError):
    """备货表里的数和系统里的计划对不上了。"""


@dataclass(frozen=True)
class ApprovalConfig:
    workflow_id: str
    fields: dict[str, dict[str, str]]
    # 表里写什么算“没通过”（2026-12-26 整列统计过：审批通过、审批中、已撤销、审批拒绝、空白）。
    # 这些字是钉钉流程自动回填的，将来可能变，所以放在配置里。
    rejected: tuple[str, ...] = ("审批拒绝", "已撤销")


def approval_config(raw: object | None = None) -> ApprovalConfig:
    """配置文件里单独的一段；没有这一段时原来的同步照常，只是不能提交审批。"""
    if raw is None:
        try:
            raw = json.loads(_configuration_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise _unavailable("钉钉备货计划同步配置不可用") from error
    if isinstance(raw, dict) and "approval" in raw:
        section = raw["approval"]
    elif isinstance(raw, dict) and "workflowId" in raw:
        section = raw
    else:
        raise _unavailable("备货审批的钉钉字段还没有配置")
    if not isinstance(section, dict):
        raise _unavailable("备货审批的钉钉字段配置无效")
    workflow_id, fields = section.get("workflowId"), section.get("fields")
    if (
        not isinstance(workflow_id, str) or not workflow_id
        or not isinstance(fields, dict) or set(fields) != set(APPROVAL_FIELDS)
        or any(
            not isinstance(field, dict) or set(field) != {"id", "name", "type"}
            or any(not isinstance(value, str) or not value for value in field.values())
            for field in fields.values()
        )
    ):
        raise _unavailable("备货审批的钉钉字段配置无效")
    rejected = section.get("rejectedStatuses", list(ApprovalConfig.rejected))
    if not isinstance(rejected, list) or any(
        not isinstance(value, str) or not value or value in {"审批中", "审批通过"} for value in rejected
    ):
        raise _unavailable("备货审批的钉钉字段配置无效")
    return ApprovalConfig(workflow_id, fields, tuple(rejected))


SWITCHES_CORRUPT_MESSAGE = "备货审批本地开关文件已损坏，已自动保持关闭，请联系维护人员检查"
SWITCHES_MAX_BYTES = 65_536
SWITCHES_REQUIRED_KEYS = frozenset({"version", "enabled", "systemLaunch"})
SWITCHES_ALLOWED_KEYS = frozenset({"version", "enabled", "systemLaunch", "updatedAt", "updatedBy"})


def _switches_override_path() -> Path:
    override = os.getenv("TERUISI_DINGTALK_REPLENISHMENT_SWITCHES_PATH", "").strip()
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise _unavailable("钉钉备货审批开关路径必须是绝对路径")
        return path
    base = _configuration_path()
    return base.with_name(f"{base.stem}.local{base.suffix}")


def _read_switches_override(path: Path) -> dict[str, object] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE) from error
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > SWITCHES_MAX_BYTES:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE) from error
    try:
        fd_stat = os.fstat(fd)
        if not stat.S_ISREG(fd_stat.st_mode) or fd_stat.st_size > SWITCHES_MAX_BYTES:
            raise _unavailable(SWITCHES_CORRUPT_MESSAGE)
        chunks: list[bytes] = []
        remaining = SWITCHES_MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
    except OSError as error:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE) from error
    finally:
        os.close(fd)

    if len(raw_bytes) > SWITCHES_MAX_BYTES:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE)
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE) from error
    if not isinstance(data, dict):
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE)
    keys = set(data)
    if not (SWITCHES_REQUIRED_KEYS <= keys <= SWITCHES_ALLOWED_KEYS):
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE)
    enabled = data["enabled"]
    system_launch = data["systemLaunch"]
    version = data["version"]
    updated_at = data.get("updatedAt")
    updated_by = data.get("updatedBy")
    if (
        type(enabled) is not bool
        or type(system_launch) is not bool
        or (enabled is False and system_launch is True)
        or type(version) is not int
        or version < 1
        or (updated_at is not None and not isinstance(updated_at, str))
        or (updated_by is not None and not isinstance(updated_by, str))
    ):
        raise _unavailable(SWITCHES_CORRUPT_MESSAGE)
    return data


def _write_switches_override(target: Path, data: dict[str, object]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, 0o600)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as error:
        raise _unavailable("写入备货审批本地开关文件失败") from error
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_base_approval_metadata() -> tuple[dict[str, object], ApprovalConfig, str, str]:
    try:
        raw_base = json.loads(_configuration_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _unavailable("钉钉备货计划同步配置不可用") from error
    config = approval_config(raw_base)
    base_section = raw_base.get("base") if isinstance(raw_base, dict) else None
    table_section = raw_base.get("table") if isinstance(raw_base, dict) else None
    base_name = base_section.get("name") if isinstance(base_section, dict) and isinstance(base_section.get("name"), str) else ""
    table_name = table_section.get("name") if isinstance(table_section, dict) and isinstance(table_section.get("name"), str) else ""
    return raw_base, config, base_name, table_name


def switches(raw: object | None = None) -> dict[str, bool]:
    """两个开关：整个功能、系统代为发起。配置里没写就是关着。"""
    if raw is None:
        try:
            override = _read_switches_override(_switches_override_path())
        except InventoryApiError:
            logger.warning("replenishment_approval_switches_override_unavailable")
            return {"enabled": False, "systemLaunch": False}
        if override is not None:
            enabled = bool(override["enabled"])
            return {"enabled": enabled, "systemLaunch": enabled and bool(override["systemLaunch"])}
        try:
            raw = json.loads(_configuration_path().read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, InventoryApiError):
            logger.warning("replenishment_approval_base_config_unavailable")
            return {"enabled": False, "systemLaunch": False}
    section = raw.get("approval") if isinstance(raw, dict) else None
    section = section if isinstance(section, dict) else {}
    enabled = section.get("enabled") is True
    return {"enabled": enabled, "systemLaunch": enabled and section.get("systemLaunch") is True}


def read_approval_settings() -> dict[str, object]:
    """读取备货自动提交审批开关状态及基础配置摘要。"""
    raw_base, config, base_name, table_name = _read_base_approval_metadata()
    override = _read_switches_override(_switches_override_path())
    if override is None:
        base_switches = switches(raw_base)
        enabled = base_switches["enabled"]
        system_launch = enabled and base_switches["systemLaunch"]
        version = 0
        updated_at: str | None = None
        updated_by: str | None = None
        source = "default"
    else:
        enabled = bool(override["enabled"])
        system_launch = enabled and bool(override["systemLaunch"])
        version = int(override["version"])
        updated_at = override.get("updatedAt") or None
        updated_by = override.get("updatedBy") or None
        source = "override"

    return {
        "config": {
            "enabled": enabled,
            "systemLaunch": system_launch,
            "version": version,
            "updatedAt": updated_at,
            "updatedBy": updated_by,
            "source": source,
            "workflowId": config.workflow_id,
            "baseName": base_name,
            "tableName": table_name,
            "canWrite": True,
        }
    }


def save_approval_settings(payload: object, actor_email: str) -> dict[str, object]:
    """校验并原子写入备货审批开关覆盖文件，通过乐观锁与库存修订号保证一致性。"""
    if not isinstance(payload, dict) or set(payload) != {"enabled", "systemLaunch", "expectedVersion"}:
        raise InventoryApiError("备货审批开关请求参数无效")
    enabled = payload["enabled"]
    system_launch = payload["systemLaunch"]
    expected_version = payload["expectedVersion"]
    if type(enabled) is not bool or type(system_launch) is not bool:
        raise InventoryApiError("开关值必须是布尔值")
    if type(expected_version) is not int or expected_version < 0:
        raise InventoryApiError("版本号必须是非负整数")
    if enabled is False and system_launch is True:
        raise InventoryApiError("请先开启「备货自动提交审批」总开关，再开启「系统自动发起」", status=400)

    target = _switches_override_path()

    with transaction.atomic():
        lock_active_authority()
        revision_value(for_update=True)
        _raw_base, config, base_name, table_name = _read_base_approval_metadata()
        current = _read_switches_override(target)
        current_version = 0 if current is None else int(current["version"])
        if current_version != expected_version:
            raise InventoryApiError("备货审批开关已被修改，请重新加载后保存", code="version_conflict", status=409)
        next_version = current_version + 1
        updated_at = timezone.now().isoformat()
        updated_by = actor_email.strip().lower()[:320]
        next_override: dict[str, object] = {
            "version": next_version,
            "enabled": enabled,
            "systemLaunch": system_launch,
            "updatedAt": updated_at,
            "updatedBy": updated_by,
        }
        bump_revision({
            "kind": "replenishment_approval_settings",
            "enabled": enabled,
            "systemLaunch": system_launch,
        })
        _write_switches_override(target, next_override)
        return {
            "config": {
                "enabled": enabled,
                "systemLaunch": enabled and system_launch,
                "version": next_version,
                "updatedAt": updated_at,
                "updatedBy": updated_by or None,
                "source": "override",
                "workflowId": config.workflow_id,
                "baseName": base_name,
                "tableName": table_name,
                "canWrite": True,
            }
        }


def _put(url: str, headers: dict[str, str], content: bytes) -> None:
    if not url.startswith("https://"):
        raise _unavailable("钉钉返回的附件上传地址无效")
    request = urllib.request.Request(url, data=content, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_SECONDS) as response:
            if response.status not in (200, 201, 204):
                raise _unavailable("附图上传失败")
    except (OSError, ValueError, urllib.error.URLError):
        # 不带原异常：里面有带签名的上传地址。
        logger.warning("replenishment_attachment_put_failed")
        raise _unavailable("附图上传失败") from None


def _empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _number(value: object) -> int | float | None:
    if _empty(value):
        return None
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


class State(tuple):
    """（备货审批状态, 审批链接）。``quantity`` 是同一次读到的这一行备货数量，没填是 None。"""

    def __new__(cls, status: str, url: str, quantity: int | float | None) -> "State":
        state = super().__new__(cls, (status, url))
        state.quantity = quantity
        return state


class ApprovalTable:
    def __init__(
        self,
        gateway: DingTalkReplenishmentGateway,
        config: ApprovalConfig | dict | None = None,
        *,
        put: Callable[[str, dict[str, str], bytes], None] = _put,
    ):
        self.gateway = gateway
        self.config = config if isinstance(config, ApprovalConfig) else approval_config(config)
        self.put = put

    def _id(self, key: str) -> str:
        return self.config.fields[key]["id"]

    def _name(self, key: str) -> str:
        return self.config.fields[key]["name"]

    def _location(self) -> list[str]:
        target = self.gateway.target
        return ["--base-id", target.base_id, "--table-id", target.table_id]

    def verify_schema(self) -> None:
        _table_name, actual = self.gateway.table_schema()
        for field in self.config.fields.values():
            if actual.get(field["id"]) != (field["name"], field["type"]):
                self.gateway._invalidate_table_cache()
                raise _unavailable(f"钉钉字段“{field['name']}”已变化，请管理员重新核验映射")

    def _records(self, record_ids: Sequence[str], field_ids: Sequence[str]) -> dict[str, dict[str, object]]:
        unique_ids = list(dict.fromkeys(record_ids))
        if not unique_ids:
            return {}
        found: dict[str, dict[str, object]] = {}
        field_ids_arg = ",".join(field_ids)
        for start in range(0, len(unique_ids), 100):
            chunk = unique_ids[start:start + 100]
            payload = self.gateway.cli.run(
                "aitable", "record", "query", *self._location(),
                "--record-ids", ",".join(chunk), "--field-ids", field_ids_arg,
            )
            rows = _data(payload).get("records")
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("cells"), dict) for row in rows
            ):
                raise _unavailable("钉钉备货记录读取失败")
            chunk_found = {str(row.get("recordId")): row["cells"] for row in rows}
            missing = [record_id for record_id in chunk if record_id not in chunk_found]
            if missing:
                raise _unavailable(f"钉钉备货表里有 {len(missing)} 行读不到")
            found.update(chunk_found)
        return found

    def _cells_of(self, record_id: str, *keys: str) -> dict[str, object]:
        return self._records([record_id], [self._id(key) for key in keys])[record_id]

    def _text(self, key: str, value: object) -> str:
        """文字、单选、链接三种写法；认不出的写法报错。"""
        if _empty(value):
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            for name in ("link", "url", "name", "text"):
                if isinstance(value.get(name), str) and value[name].strip():
                    return value[name].strip()
        raise _unavailable(f"钉钉字段“{self._name(key)}”的内容读不出来")

    def read_rows(self, plans: Sequence[ReplenishmentPlanItem]) -> list[dict[str, object]]:
        """按备货编号从小到大返回从表里读回来的行；任何一行和计划对不上就停。"""
        for plan in plans:
            if not plan.dingtalk_record_id:
                raise _unavailable(f"{plan.product_code} 还没有写进备货表", status=409)
        fields = self.gateway.target.fields
        records = self._records(
            [plan.dingtalk_record_id for plan in plans],
            [*(field["id"] for field in fields.values()), *(self._id(key) for key in APPROVAL_FIELDS)],
        )
        rows = []
        for plan in plans:
            cells = records[plan.dingtalk_record_id]
            expected = self.gateway._cells(plan)
            try:
                self.gateway._verify_record({"cells": cells}, expected)
            except InventoryApiError as error:
                raise RowChanged(f"{plan.product_code}：{error}", code="conflict", status=409) from error
            read = lambda key: cells.get(fields[key]["id"])
            number = cells.get(self._id("recordNo"))
            # 自动编号读回来的写法本机文档没有说明，只认设计里的这一种，别的停下，不猜。
            if not isinstance(number, str) or not RECORD_NO_RE.fullmatch(number.strip()):
                raise _unavailable(f"{plan.product_code} 在备货表里读不到备货编号（读到的写法认不出）")
            number = number.strip()
            brand = read("brand")
            rows.append({
                "planId": plan.id, "recordId": plan.dingtalk_record_id, "no": number,
                "productCode": read("productCode"), "productName": read("productName"),
                "brand": brand.get("name", "") if isinstance(brand, dict) else "",
                "supplier": str(read("supplier") or "").strip(),
                "planType": read("planType") or "",
                "orderDate": str(read("orderDate") or "")[:10],
                "stock": _number(read("currentStockQuantity")), "sales30d": _number(read("sales30dQuantity")),
                "quantity": _number(read("plannedQuantity")), "coverageDays": _number(read("coverageDays")),
                "arrivalDate": str(read("expectedArrivalDate") or "")[:10], "notes": read("notes") or "",
                "approvalStatus": self._text("approvalStatus", cells.get(self._id("approvalStatus"))),
                "approvalUrl": self._text("approvalUrl", cells.get(self._id("approvalUrl"))),
            })
        return sorted(rows, key=lambda row: int(re.search(r"\d+$", row["no"]).group()))

    def mismatched_plans(
        self, plans: Sequence[ReplenishmentPlanItem],
    ) -> list[tuple[ReplenishmentPlanItem, int | float | None]]:
        """批量查表比对，一次取回（自动百行分片），避免逐行 N+1 查表。"""
        linked = [plan for plan in plans if plan.dingtalk_record_id]
        if not linked:
            return []
        fields = self.gateway.target.fields
        qty_field_id = fields["plannedQuantity"]["id"]
        records = self._records(
            [plan.dingtalk_record_id for plan in linked],
            [field["id"] for field in fields.values()],
        )
        mismatched: list[tuple[ReplenishmentPlanItem, int | float | None]] = []
        for plan in linked:
            cells = records[plan.dingtalk_record_id]
            try:
                self.gateway._verify_record({"cells": cells}, self.gateway._cells(plan))
            except InventoryApiError:
                mismatched.append((plan, _number(cells.get(qty_field_id))))
        return mismatched

    def _attached(self, record_id: str) -> list[tuple[str, int | None]]:
        value = self._cells_of(record_id, "attachments").get(self._id("attachments"))
        if _empty(value):
            return []
        found = []
        for item in value if isinstance(value, list) else [None]:
            name = next((item[key] for key in ("filename", "fileName", "name")
                         if isinstance(item.get(key), str)), None) if isinstance(item, dict) else None
            if not name:
                raise _unavailable(f"钉钉字段“{self._name('attachments')}”的内容读不出来")
            found.append((name, item.get("size")))
        return found

    def attached(self, record_id: str, names: Sequence[str]) -> bool:
        """这些图是否都在、且没有别的东西。"""
        return sorted(name for name, _ in self._attached(record_id)) == sorted(names)

    def attach(
        self, record_id: str, files: Sequence[tuple[str, bytes]], *, replaceable: Sequence[str] = ()
    ) -> None:
        """传一次并读回确认。已经在的不再传；里面有别的附件就停，不替换。

        replaceable 是作废那次自己传过的文件名：只有这一格里全是它们时才整格换掉
        （重新出图时文件名可能一样、内容已经变了，不能当成已经在）。
        """
        names = [name for name, _ in files]
        existing = self._attached(record_id)
        have = {name for name, _ in existing}
        if existing and not have <= set(replaceable):
            if sorted(name for name, _ in existing) == sorted(names):
                return
            raise _unavailable(f"备货表这一行的“{self._name('attachments')}”已经有别的附件，没有覆盖", status=409)
        tokens = []
        for name, content in files:
            payload = _data(self.gateway.cli.run(
                "aitable", "attachment", "upload", "--base-id", self.gateway.target.base_id,
                "--file-name", name, "--size", str(len(content)), "--mime-type", "image/png",
            ))
            url, token, headers = payload.get("uploadUrl"), payload.get("fileToken"), payload.get("uploadHeaders")
            if not isinstance(url, str) or not isinstance(token, str) or not token or not isinstance(headers, dict):
                raise _unavailable("钉钉没有给出附件上传地址")
            self.put(url, {str(key): str(value) for key, value in headers.items()}, content)
            tokens.append({"fileToken": token})
        self._update(record_id, {self._id("attachments"): tokens})
        if not self.attached(record_id, names):
            raise _unavailable("附图上传后在备货表里读不全")

    def _update(self, record_id: str, cells: dict[str, object]) -> None:
        self.gateway.cli.run(
            "aitable", "record", "update", *self._location(), "--records",
            json.dumps([{"recordId": record_id, "cells": cells}], ensure_ascii=False, separators=(",", ":")),
        )

    def approval_state(self, record_id: str) -> tuple[str, str]:
        """（备货审批状态, 审批链接），另带备货数量。"""
        return self.approval_states([record_id])[record_id]

    def approval_states(self, record_ids: Sequence[str]) -> dict[str, State]:
        found = {}
        quantity = self.gateway.target.fields["plannedQuantity"]["id"]
        for start in range(0, len(record_ids), 100):
            part = list(record_ids[start:start + 100])
            records = self._records(part, [self._id("approvalStatus"), self._id("approvalUrl"), quantity])
            for record_id in part:
                cells = records[record_id]
                found[record_id] = State(
                    self._text("approvalStatus", cells.get(self._id("approvalStatus"))),
                    self._text("approvalUrl", cells.get(self._id("approvalUrl"))),
                    _number(cells.get(quantity)),
                )
        return found

    def mark(self, record_id: str, status: str, *, url: str = "", previous: Sequence[str] = ()) -> None:
        """只写“备货审批状态”和“查看审批单”。这两列里是空的、或是自己上次写的才写。"""
        current_status, current_url = self.approval_state(record_id)
        if current_status not in {"", status, *previous} or current_url not in {"", url}:
            raise _unavailable("备货表这一行的审批状态或审批单已经有内容，没有覆盖", status=409)
        cells: dict[str, object] = {}
        if current_status != status:
            cells[self._id("approvalStatus")] = status
        if url and current_url != url:
            kind = self.config.fields["approvalUrl"]["type"]
            cells[self._id("approvalUrl")] = {"text": "审批单", "link": url} if kind == "url" else url
        if not cells:
            return
        self._update(record_id, cells)
        written_status, written_url = self.approval_state(record_id)
        if written_status != status or (url and written_url != url):
            raise _unavailable("备货表的审批标记写入后回查不一致")

    def mark_many(self, entries: Sequence[tuple[str, str, str, Sequence[str]]]) -> list[str]:
        """（行, 状态, 链接, 可以覆盖的旧状态）一次读、一次写、一次回查。返回没能写上的行。"""
        current = self.approval_states([record_id for record_id, *_ in entries])
        refused, updates, wanted = [], [], {}
        for record_id, status, url, previous in entries:
            current_status, current_url = current[record_id]
            if current_status not in {"", status, *previous} or current_url not in {"", url}:
                refused.append(record_id)
                continue
            cells: dict[str, object] = {}
            if current_status != status:
                cells[self._id("approvalStatus")] = status
            if url and current_url != url:
                kind = self.config.fields["approvalUrl"]["type"]
                cells[self._id("approvalUrl")] = {"text": "审批单", "link": url} if kind == "url" else url
            if cells:
                updates.append({"recordId": record_id, "cells": cells})
                wanted[record_id] = (status, url)
        for start in range(0, len(updates), 100):
            self.gateway.cli.run(
                "aitable", "record", "update", *self._location(), "--records",
                json.dumps(updates[start:start + 100], ensure_ascii=False, separators=(",", ":")),
            )
        written = self.approval_states(list(wanted)) if wanted else {}
        return refused + [
            record_id for record_id, (status, url) in wanted.items()
            if written[record_id][0] != status or (url and written[record_id][1] != url)
        ]

    def clear_approval(self, record_id: str, old_url: str, old_files: Sequence[str]) -> None:
        """重新提交前清掉上一次的审批状态、链接和图。链接换过就不动。"""
        status, url = self.approval_state(record_id)
        if url and url != old_url:
            raise _unavailable(
                "备货表这一行的审批单换过了，没有清，请看一下。撤销那张单后，把这一行的审批状态和审批单两格清空，再回“继续”",
                status=409)
        if status or url:
            self._update(record_id, {self._id("approvalStatus"): "", self._id("approvalUrl"): ""})
            if any(self.approval_state(record_id)):
                raise _unavailable(
                    "备货表里原来的审批状态或链接没清掉，请手工清空这两格后回复“继续”", status=409)
        existing = self._attached(record_id) if old_files else []
        if existing and {name for name, _ in existing} <= set(old_files):
            self._update(record_id, {self._id("attachments"): []})
            if self._attached(record_id):
                raise _unavailable("备货表里原来的附图没清掉，请手工删掉后回复“继续”", status=409)

    def run_flow(self, record_id: str) -> str:
        """对一行运行“备货流程发起”。官方说明这一步不幂等：调用方不得因为报错而重跑。"""
        payload = self.gateway.cli.run(
            "aitable", "workflow", "run", "--base-id", self.gateway.target.base_id,
            "--workflow-id", self.config.workflow_id, "--table-id", self.gateway.target.table_id,
            "--record-ids", record_id, "--yes",
        )
        results = _data(payload).get("results")
        if isinstance(results, list) and any(
            isinstance(item, dict) and item.get("success") is False for item in results
        ):
            raise FlowRejected("钉钉没有接受这次发起，审批没有发起", code="conflict", status=409)
        match = re.search(r'"executionId": "([^"]{1,128})"', json.dumps(payload, ensure_ascii=False))
        if not match:
            raise _unavailable("钉钉没有返回流程执行编号")
        return match.group(1)
