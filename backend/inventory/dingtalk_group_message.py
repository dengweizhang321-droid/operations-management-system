from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
import hashlib
import json
import logging
import re

from django.db import transaction
from django.utils import timezone

from .dingtalk_sync import DwsCli, NAME_SPLIT_RE, load_target, sync_replenishment_plan
from .errors import InventoryApiError
from .models import ReplenishmentGroupDelivery, ReplenishmentPlanItem
from .revisions import bump_revision
from .write_requests import lock_active_authority


logger = logging.getLogger(__name__)
PLAN_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
MAX_PLAN_COUNT = 50
GROUP_MARKDOWN_MAX_CHARS = 4600
GROUP_MARKDOWN_MAX_BYTES = 18500
APPROVED_GROUP_NAME = "志高/特睿思备货计划群"
APPROVED_ROBOT_NAME = "志高助手"


def _records(value: object) -> Iterable[dict[str, object]]:
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _records(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _records(nested)


def _field(record: dict[str, object], names: tuple[str, ...]) -> str:
    for name in names:
        value = record.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _page_value(payload: object, field: str) -> object | None:
    for record in _records(payload):
        if field in record:
            return record[field]
    return None


def _exact_identity(
    payloads: Iterable[object],
    *,
    expected_name: str,
    name_fields: tuple[str, ...],
    id_fields: tuple[str, ...],
    label: str,
) -> str:
    matches: dict[str, dict[str, object]] = {}
    for payload in payloads:
        for record in _records(payload):
            if _field(record, name_fields) != expected_name:
                continue
            identity = _field(record, id_fields)
            if identity:
                matches[identity] = record
    if len(matches) != 1:
        raise InventoryApiError(
            f"{label}“{expected_name}”精确匹配到 {len(matches)} 个对象，拒绝发送",
            code="conflict",
            status=409,
        )
    return next(iter(matches))


class DingTalkGroupGateway:
    def __init__(self, cli: DwsCli | None = None):
        target = load_target()
        self.cli = cli or DwsCli(target)

    def resolve_group(self, group_name: str) -> str:
        pages: list[object] = []
        cursor = "0"
        for _ in range(5):
            payload = self.cli.run(
                "chat", "search", "--query", group_name,
                "--limit", "20", "--cursor", cursor,
            )
            pages.append(payload)
            if _page_value(payload, "hasMore") is not True:
                break
            next_cursor = _page_value(payload, "nextCursor")
            if not isinstance(next_cursor, (str, int)) or str(next_cursor) == cursor:
                raise InventoryApiError("钉钉群搜索分页游标无效", code="service_unavailable", status=503)
            cursor = str(next_cursor)
        return _exact_identity(
            pages,
            expected_name=group_name,
            name_fields=("title", "name", "groupName", "conversationTitle"),
            id_fields=("openConversationId", "conversationId", "chatId"),
            label="钉钉群",
        )

    def resolve_robot(self, robot_name: str) -> str:
        pages: list[object] = []
        for page in range(1, 6):
            payload = self.cli.run(
                "chat", "bot", "search", "--name", robot_name,
                "--page", str(page), "--size", "50",
            )
            pages.append(payload)
            if _page_value(payload, "hasMore") is not True:
                break
        return _exact_identity(
            pages,
            expected_name=robot_name,
            name_fields=("robotName", "name", "title"),
            id_fields=("robotCode", "robot-code", "code"),
            label="钉钉机器人",
        )

    def assert_robot_in_group(self, group_id: str, robot_name: str, robot_code: str) -> None:
        payload = self.cli.run("chat", "group", "bots", "--group", group_id)
        for record in _records(payload):
            name = _field(record, ("robotName", "name", "title"))
            code = _field(record, ("robotCode", "robot-code", "code"))
            if code == robot_code or (name == robot_name and not code):
                return
        raise InventoryApiError(
            f"机器人“{robot_name}”尚未安装到指定钉钉群",
            code="conflict",
            status=409,
        )

    def resolve_user_id(self, name: str) -> str:
        payload = self.cli.run("contact", "user", "search", "--query", name)
        matches = {
            _field(record, ("userId",))
            for record in _records(payload)
            if any(_field(record, (field,)) == name for field in ("name", "nick", "flowerName"))
            and _field(record, ("userId",))
        }
        if len(matches) != 1:
            raise InventoryApiError(
                f"钉钉人员“{name}”无法唯一匹配，请在备货计划中填写钉钉中的准确姓名",
                code="invalid_request",
                status=422,
            )
        return next(iter(matches))

    def preflight(self, group_name: str, robot_name: str, buyers: list[str]) -> tuple[str, str, list[str]]:
        group_id = self.resolve_group(group_name)
        robot_code = self.resolve_robot(robot_name)
        self.assert_robot_in_group(group_id, robot_name, robot_code)
        user_ids = [self.resolve_user_id(name) for name in buyers]
        return group_id, robot_code, user_ids

    def send(self, *, group_id: str, robot_code: str, message: str, user_ids: list[str]) -> dict[str, object]:
        payload = self.cli.run(
            "chat", "+messages-send", "--as", "bot",
            "--robot-code", robot_code, "--groups", group_id,
            "--markdown", message, "--at-user-ids", ",".join(user_ids), "--yes",
        )
        _assert_send_receipt(payload)
        return payload


def _normalize_plan_ids(value: object, *, max_count: int = MAX_PLAN_COUNT) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= max_count:
        raise InventoryApiError(f"每次请选择 1 到 {max_count} 条备货计划")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not PLAN_ID_RE.fullmatch(item.strip()):
            raise InventoryApiError("备货计划 ID 无效")
        plan_id = item.strip()
        if plan_id not in seen:
            seen.add(plan_id)
            result.append(plan_id)
    return result


def _load_plans(plan_ids: list[str]) -> list[ReplenishmentPlanItem]:
    plans = {plan.id: plan for plan in ReplenishmentPlanItem.objects.filter(id__in=plan_ids)}
    if len(plans) != len(plan_ids):
        raise InventoryApiError("部分备货计划不存在，请刷新后重新选择", code="not_found", status=404)
    ordered = [plans[plan_id] for plan_id in plan_ids]
    for plan in ordered:
        if plan.status != "confirmed":
            raise InventoryApiError("只有已确认的备货计划才能发送钉钉群", code="conflict", status=409)
        if not plan.supplier.strip():
            raise InventoryApiError(f"{plan.product_code} 缺少对应工厂，拒绝发送", status=422)
        buyers = [name.strip() for name in NAME_SPLIT_RE.split(plan.buyer) if name.strip()]
        if len(buyers) != 1:
            raise InventoryApiError(f"{plan.product_code} 必须填写一名准确的对应采购", status=422)
    return ordered


def _group_plans(
    plans: list[ReplenishmentPlanItem],
) -> list[tuple[str, list[tuple[str, list[ReplenishmentPlanItem]]]]]:
    grouped: dict[str, dict[str, list[ReplenishmentPlanItem]]] = defaultdict(lambda: defaultdict(list))
    for plan in plans:
        buyer = next(name.strip() for name in NAME_SPLIT_RE.split(plan.buyer) if name.strip())
        grouped[buyer][plan.supplier.strip()].append(plan)
    result: list[tuple[str, list[tuple[str, list[ReplenishmentPlanItem]]]]] = []
    for buyer in sorted(grouped, key=lambda value: value.casefold()):
        suppliers: list[tuple[str, list[ReplenishmentPlanItem]]] = []
        for supplier in sorted(
            grouped[buyer],
            key=lambda value: (
                min((plan.product_code.casefold(), plan.id) for plan in grouped[buyer][value]),
                value.casefold(),
            ),
        ):
            items = sorted(grouped[buyer][supplier], key=lambda plan: (plan.product_code.casefold(), plan.id))
            suppliers.append((supplier, items))
        result.append((buyer, suppliers))
    return result


def _message(
    plans: list[ReplenishmentPlanItem],
    mention_by_buyer: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    grouped = _group_plans(plans)
    sections: list[str] = []
    for buyer, suppliers in grouped:
        mention = (mention_by_buyer or {}).get(buyer, buyer)
        lines = [f"@{mention}"]
        for supplier, items in suppliers:
            lines.append(f"**▸ {supplier}（{len(items)} 条）**")
            lines.extend(
                f"{plan.product_code} {plan.product_name}，× {int(plan.planned_quantity)}台"
                for plan in items
            )
        sections.append("  \n".join(lines))
    return "\n\n".join(sections), [buyer for buyer, _ in grouped]


def _wrap_header_footer(body: str, header: str, footer: str) -> str:
    if header:
        body = f"{header}\n\n{body}"
    if footer:
        body = f"{body}\n\n{footer}"
    return body


def _fits_group_budget(display: str, provider: str) -> bool:
    return (
        len(display) <= GROUP_MARKDOWN_MAX_CHARS
        and len(provider) <= GROUP_MARKDOWN_MAX_CHARS
        and len(display.encode("utf-8")) <= GROUP_MARKDOWN_MAX_BYTES
        and len(provider.encode("utf-8")) <= GROUP_MARKDOWN_MAX_BYTES
    )


def _render_compact_body(
    grouped: list[tuple[str, list[tuple[str, list[ReplenishmentPlanItem]]]]],
    mention_by_buyer: dict[str, str] | None,
    *,
    limit_per_supplier: int | None,
    supplier_cap: int | None = None,
    drop_per_supplier_note: bool = False,
) -> str:
    sections: list[str] = []
    for buyer, suppliers in grouped:
        mention = (mention_by_buyer or {}).get(buyer, buyer)
        lines = [f"@{mention}"]
        shown_suppliers = suppliers if supplier_cap is None else suppliers[:supplier_cap]
        hidden_suppliers = [] if supplier_cap is None else suppliers[supplier_cap:]
        for supplier, items in shown_suppliers:
            sum_qty = sum(int(plan.planned_quantity) for plan in items)
            lines.append(f"**▸ {supplier}（{len(items)} 条，合计 {sum_qty} 台）**")
            if limit_per_supplier is None or len(items) <= limit_per_supplier + 1:
                if limit_per_supplier == 0:
                    if not drop_per_supplier_note:
                        lines.append(f"（共 {len(items)} 条、合计 {sum_qty} 台，完整明细见审批单批量附图）")
                else:
                    tokens = [f"{plan.product_code}×{int(plan.planned_quantity)}台" for plan in items]
                    for start in range(0, len(tokens), 12):
                        lines.append("、".join(tokens[start:start + 12]))
            elif limit_per_supplier == 0:
                if not drop_per_supplier_note:
                    lines.append(f"（共 {len(items)} 条、合计 {sum_qty} 台，完整明细见审批单批量附图）")
            else:
                head_tokens = [
                    f"{plan.product_code}×{int(plan.planned_quantity)}台"
                    for plan in items[:limit_per_supplier]
                ]
                for start in range(0, len(head_tokens), 12):
                    lines.append("、".join(head_tokens[start:start + 12]))
                last = items[-1]
                rest = len(items) - limit_per_supplier - 1
                lines.append(
                    f"… {last.product_code}×{int(last.planned_quantity)}台"
                    f"（本厂其余 {rest} 条已同步钉钉备货管理表，完整明细见审批单批量附图）"
                )
        if hidden_suppliers:
            rem_items = sum(len(items) for _, items in hidden_suppliers)
            rem_qty = sum(int(p.planned_quantity) for _, items in hidden_suppliers for p in items)
            lines.append(
                f"… 另有 {len(hidden_suppliers)} 家供应商（共 {rem_items} 条、合计 {rem_qty} 台，完整明细见审批单批量附图）"
            )
        elif drop_per_supplier_note:
            lines.append("（完整明细见审批单批量附图）")
        sections.append("  \n".join(lines))
    return "\n\n".join(sections)


def _render_group_pair(
    plans: list[ReplenishmentPlanItem],
    buyers: list[str],
    user_ids: list[str],
    *,
    header: str = "",
    footer: str = "",
) -> tuple[str, str]:
    mention_map = dict(zip(buyers, user_ids))
    # 档 1（默认）：与现行 _message 逐字一致
    raw_display, _ = _message(plans)
    raw_provider, _ = _message(plans, mention_map)
    display1 = _wrap_header_footer(raw_display, header, footer)
    provider1 = _wrap_header_footer(raw_provider, header, footer)
    if _fits_group_budget(display1, provider1):
        return display1, provider1

    grouped = _group_plans(plans)
    # 档 2（全量紧凑）
    display2 = _wrap_header_footer(
        _render_compact_body(grouped, None, limit_per_supplier=None), header, footer,
    )
    provider2 = _wrap_header_footer(
        _render_compact_body(grouped, mention_map, limit_per_supplier=None), header, footer,
    )
    if _fits_group_budget(display2, provider2):
        return display2, provider2

    # 档 3（超长编码兜底）：二分求最大均匀可见条数 K，确保展示版与实发版严格同档同 K
    max_len = max((len(items) for _, suppliers in grouped for _, items in suppliers), default=1)
    lo, hi = 1, max(1, max_len - 1)
    best_pair: tuple[str, str] | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        d_mid = _wrap_header_footer(
            _render_compact_body(grouped, None, limit_per_supplier=mid), header, footer,
        )
        p_mid = _wrap_header_footer(
            _render_compact_body(grouped, mention_map, limit_per_supplier=mid), header, footer,
        )
        if _fits_group_budget(d_mid, p_mid):
            best_pair = (d_mid, p_mid)
            lo = mid + 1
        else:
            hi = mid - 1
    if best_pair is not None:
        return best_pair

    # 极端多供应商：每厂仅保留标题 + 汇总提示
    display0 = _wrap_header_footer(
        _render_compact_body(grouped, None, limit_per_supplier=0), header, footer,
    )
    provider0 = _wrap_header_footer(
        _render_compact_body(grouped, mention_map, limit_per_supplier=0), header, footer,
    )
    if _fits_group_budget(display0, provider0):
        return display0, provider0

    # 超极端兜底：去掉每厂重复提示句，仍超限时二分缩减供应商行数
    display_min = _wrap_header_footer(
        _render_compact_body(grouped, None, limit_per_supplier=0, drop_per_supplier_note=True),
        header, footer,
    )
    provider_min = _wrap_header_footer(
        _render_compact_body(grouped, mention_map, limit_per_supplier=0, drop_per_supplier_note=True),
        header, footer,
    )
    if _fits_group_budget(display_min, provider_min):
        return display_min, provider_min

    max_sup = max((len(suppliers) for _, suppliers in grouped), default=1)
    lo_s, hi_s = 1, max_sup
    best_sup: tuple[str, str] | None = None
    while lo_s <= hi_s:
        mid_s = (lo_s + hi_s) // 2
        d_s = _wrap_header_footer(
            _render_compact_body(
                grouped, None, limit_per_supplier=0, supplier_cap=mid_s, drop_per_supplier_note=True,
            ),
            header, footer,
        )
        p_s = _wrap_header_footer(
            _render_compact_body(
                grouped, mention_map, limit_per_supplier=0, supplier_cap=mid_s, drop_per_supplier_note=True,
            ),
            header, footer,
        )
        if _fits_group_budget(d_s, p_s):
            best_sup = (d_s, p_s)
            lo_s = mid_s + 1
        else:
            hi_s = mid_s - 1
    if best_sup is not None:
        return best_sup

    # 最终采购桶收敛兜底：先缩更长的 header/footer，再对顶行可见 @采购 人数二分收敛（底层 --at-user-ids 仍传全量）
    total_qty = sum(int(plan.planned_quantity) for plan in plans)
    supplier_count = len({plan.supplier.strip() for plan in plans if plan.supplier.strip()})
    summary_line = (
        f"共 {len(plans)} 条备货计划、合计 {total_qty} 台"
        f"（涉及 {len(buyers)} 名采购、{supplier_count} 家工厂，完整明细见审批单批量附图）"
    )

    def _clip(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[:limit - 1] + "…"

    def _flat_pair(visible_buyers: int, hdr: str, ftr: str) -> tuple[str, str]:
        if visible_buyers >= len(buyers):
            d_head = " ".join(f"@{buyer}" for buyer in buyers)
            p_head = " ".join(f"@{mention_map.get(buyer, buyer)}" for buyer in buyers)
        elif visible_buyers > 0:
            d_head = " ".join(f"@{buyer}" for buyer in buyers[:visible_buyers]) + f" 等 {len(buyers)} 名采购"
            p_head = (
                " ".join(f"@{mention_map.get(buyer, buyer)}" for buyer in buyers[:visible_buyers])
                + f" 等 {len(buyers)} 名采购"
            )
        else:
            d_head = p_head = f"涉及 {len(buyers)} 名采购"
        return (
            _wrap_header_footer(f"{d_head}  \n{summary_line}", hdr, ftr),
            _wrap_header_footer(f"{p_head}  \n{summary_line}", hdr, ftr),
        )

    eff_header, eff_footer = header, footer
    d_flat, p_flat = _flat_pair(len(buyers), eff_header, eff_footer)
    if _fits_group_budget(d_flat, p_flat):
        return d_flat, p_flat

    for cap in (180, 80):
        if len(eff_header) >= len(eff_footer):
            if len(eff_header) > cap:
                eff_header = _clip(eff_header, cap)
                d_flat, p_flat = _flat_pair(len(buyers), eff_header, eff_footer)
                if _fits_group_budget(d_flat, p_flat):
                    return d_flat, p_flat
            if len(eff_footer) > cap:
                eff_footer = _clip(eff_footer, cap)
                d_flat, p_flat = _flat_pair(len(buyers), eff_header, eff_footer)
                if _fits_group_budget(d_flat, p_flat):
                    return d_flat, p_flat
        else:
            if len(eff_footer) > cap:
                eff_footer = _clip(eff_footer, cap)
                d_flat, p_flat = _flat_pair(len(buyers), eff_header, eff_footer)
                if _fits_group_budget(d_flat, p_flat):
                    return d_flat, p_flat
            if len(eff_header) > cap:
                eff_header = _clip(eff_header, cap)
                d_flat, p_flat = _flat_pair(len(buyers), eff_header, eff_footer)
                if _fits_group_budget(d_flat, p_flat):
                    return d_flat, p_flat

    lo_m, hi_m = 0, len(buyers) - 1
    best_flat: tuple[str, str] | None = None
    while lo_m <= hi_m:
        mid_m = (lo_m + hi_m) // 2
        d_m, p_m = _flat_pair(mid_m, eff_header, eff_footer)
        if _fits_group_budget(d_m, p_m):
            best_flat = (d_m, p_m)
            lo_m = mid_m + 1
        else:
            hi_m = mid_m - 1
    if best_flat is not None:
        return best_flat
    return _flat_pair(0, eff_header, eff_footer)


def _assert_send_receipt(payload: dict[str, object]) -> None:
    if payload.get("ok") is True:
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("success") is not False:
            return
    requested = payload.get("requestedCount")
    succeeded = payload.get("succeededCount")
    failed = payload.get("failedCount")
    results = payload.get("results")
    failures = payload.get("failures")
    if (
        requested == 1
        and succeeded == 1
        and failed == 0
        and isinstance(results, list)
        and len(results) == 1
        and isinstance(failures, list)
        and len(failures) == 0
    ):
        return
    raise InventoryApiError("钉钉消息发送回执未确认成功", code="service_unavailable", status=503)


def _target_name(value: object, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise InventoryApiError(f"{label}配置无效", code="service_unavailable", status=503)
    return value.strip()


def build_group_preview(
    plan_ids_value: object,
    target_group_name: object,
    robot_name: object,
    *,
    gateway: DingTalkGroupGateway | None = None,
    chunk_suffix: str = "",
    footer: str = "",
    header: str = "",
    max_plan_count: int = MAX_PLAN_COUNT,
) -> dict[str, object]:
    plan_ids = _normalize_plan_ids(plan_ids_value, max_count=max_plan_count)
    group_name = _target_name(target_group_name, "钉钉群", 200)
    resolved_robot_name = _target_name(robot_name, "钉钉机器人", 160)
    if group_name != APPROVED_GROUP_NAME or resolved_robot_name != APPROVED_ROBOT_NAME:
        raise InventoryApiError(
            f"备货群消息只允许由“{APPROVED_ROBOT_NAME}”发送到“{APPROVED_GROUP_NAME}”",
            code="conflict",
            status=409,
        )
    plans = _load_plans(plan_ids)
    _, buyers = _message(plans)
    active_gateway = gateway or DingTalkGroupGateway()
    group_id, robot_code, user_ids = active_gateway.preflight(group_name, resolved_robot_name, buyers)
    if len(user_ids) != len(buyers):
        raise InventoryApiError("钉钉采购人员解析结果不完整", code="service_unavailable", status=503)
    message, provider_message = _render_group_pair(plans, buyers, user_ids, header=header, footer=footer)
    token_payload: dict[str, object] = {
        "planIds": sorted(plan_ids),
        "targetGroupName": group_name,
        "robotName": resolved_robot_name,
        "message": message,
        "buyerNames": buyers,
        "providerMessageSha256": hashlib.sha256(provider_message.encode("utf-8")).hexdigest(),
    }
    if chunk_suffix:
        token_payload["chunkSuffix"] = chunk_suffix
    canonical = json.dumps(token_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    token = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "ok": True,
        "status": "preview",
        "planIds": plan_ids,
        "planCount": len(plans),
        "targetGroupName": group_name,
        "robotName": resolved_robot_name,
        "message": message,
        "buyerNames": buyers,
        "previewToken": token,
        "_groupId": group_id,
        "_robotCode": robot_code,
        "_userIds": user_ids,
        "_providerMessage": provider_message,
    }


def _public_preview(preview: dict[str, object]) -> dict[str, object]:
    return {key: value for key, value in preview.items() if not key.startswith("_")}


def preview_group_message(
    plan_ids: object,
    target_group_name: object,
    robot_name: object,
    *,
    gateway: DingTalkGroupGateway | None = None,
) -> dict[str, object]:
    return _public_preview(build_group_preview(
        plan_ids, target_group_name, robot_name, gateway=gateway,
    ))


def _deliver_preview(
    preview: dict[str, object],
    actor_email: str,
    active_gateway: DingTalkGroupGateway,
    guard: Callable[[], None] | None = None,
) -> dict[str, object]:
    """guard 在占下发送记录的同一个事务里跑：这时别人刚占下的也看得见，抛错就不发。"""
    preview_token = str(preview["previewToken"])
    message = str(preview["message"])
    message_sha256 = hashlib.sha256(message.encode("utf-8")).hexdigest()
    with transaction.atomic():
        lock_active_authority()
        existing = ReplenishmentGroupDelivery.objects.select_for_update().filter(
            idempotency_key=preview_token,
        ).first()
        if existing is not None:
            if existing.status == "delivered":
                return {
                    **_public_preview(preview),
                    "status": "already_delivered",
                    "deliveryId": str(existing.id),
                }
            raise InventoryApiError(
                "同一批备货消息已有发送中或结果待核对的记录，拒绝重复发送",
                code="conflict",
                status=409,
            )
        if guard is not None:
            guard()
        delivery = ReplenishmentGroupDelivery.objects.create(
            idempotency_key=preview_token,
            plan_ids=list(preview["planIds"]),
            target_group_name=str(preview["targetGroupName"]),
            robot_name=str(preview["robotName"]),
            message_sha256=message_sha256,
            message_text=message,
            status="sending",
            claimed_by=actor_email[:320],
        )

    try:
        receipt = active_gateway.send(
            group_id=str(preview["_groupId"]),
            robot_code=str(preview["_robotCode"]),
            message=str(preview["_providerMessage"]),
            user_ids=[str(value) for value in preview["_userIds"]],
        )
    except Exception as error:
        with transaction.atomic():
            lock_active_authority()
            current = ReplenishmentGroupDelivery.objects.select_for_update().get(id=delivery.id)
            if current.status == "sending":
                current.status = "uncertain"
                current.error_code = type(error).__name__[:120]
                current.save(update_fields=["status", "error_code", "updated_at"])
        raise

    receipt_sha256 = hashlib.sha256(json.dumps(
        receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    with transaction.atomic():
        lock_active_authority()
        current = ReplenishmentGroupDelivery.objects.select_for_update().get(id=delivery.id)
        if current.status != "sending":
            raise InventoryApiError("备货群消息发送状态已变化", code="version_conflict", status=409)
        current.status = "delivered"
        current.provider_receipt = f"dws-sha256:{receipt_sha256}"
        current.error_code = ""
        current.delivered_at = timezone.now()
        current.save(update_fields=[
            "status", "provider_receipt", "error_code", "delivered_at", "updated_at",
        ])
        bump_revision({"kind": "replenishment_group_delivered", "deliveryId": str(current.id)})
    return {
        **_public_preview(preview),
        "status": "delivered",
        "deliveryId": str(delivery.id),
    }


def purchase_notice_key(approval_id: int) -> str:
    return hashlib.sha256(f"replenishment-purchase-notice:{approval_id}".encode("utf-8")).hexdigest()


def send_purchase_notice(
    approval_id: int, body: str, buyers: list[str], actor_email: str,
    *, gateway: DingTalkGroupGateway | None = None,
) -> dict[str, object]:
    """审批没通过时在群里 @采购说一声。一张审批只发一次；不记在任何计划名下。"""
    active_gateway = gateway or DingTalkGroupGateway()
    group_id, robot_code, user_ids = active_gateway.preflight(APPROVED_GROUP_NAME, APPROVED_ROBOT_NAME, buyers)
    if len(user_ids) != len(buyers):
        raise InventoryApiError("钉钉采购人员解析结果不完整", code="service_unavailable", status=503)
    return _deliver_preview({
        "ok": True, "status": "preview", "planIds": [], "planCount": 0,
        "targetGroupName": APPROVED_GROUP_NAME, "robotName": APPROVED_ROBOT_NAME,
        "message": " ".join(f"@{name}" for name in buyers) + f" {body}", "buyerNames": buyers,
        "previewToken": purchase_notice_key(approval_id),
        "_groupId": group_id, "_robotCode": robot_code, "_userIds": user_ids,
        "_providerMessage": " ".join(f"@{user_id}" for user_id in user_ids) + f" {body}",
    }, actor_email, active_gateway)


def send_group_message(
    plan_ids: object,
    target_group_name: object,
    robot_name: object,
    preview_token: object,
    actor_email: str,
    *,
    gateway: DingTalkGroupGateway | None = None,
) -> dict[str, object]:
    if not isinstance(preview_token, str) or not re.fullmatch(r"[0-9a-f]{64}", preview_token):
        raise InventoryApiError("请先预览并确认本次钉钉消息")
    active_gateway = gateway or DingTalkGroupGateway()
    preview = build_group_preview(
        plan_ids, target_group_name, robot_name, gateway=active_gateway,
    )
    if preview["previewToken"] != preview_token:
        raise InventoryApiError("备货计划或钉钉目标已变化，请重新预览", code="version_conflict", status=409)

    for plan_id in preview["planIds"]:
        sync_replenishment_plan(str(plan_id), actor_email)

    return _deliver_preview(preview, actor_email, active_gateway)


def dispatch_buyer_notification(
    plan_ids_value: object,
    actor_email: str,
    *,
    target_group_name: str = APPROVED_GROUP_NAME,
    robot_name: str = APPROVED_ROBOT_NAME,
    gateway: DingTalkGroupGateway | None = None,
    dry_run: bool = False,
    sync_already_done: bool = False,
    chunk_suffix: str = "",
) -> dict[str, object]:
    plan_ids = _normalize_plan_ids(plan_ids_value)
    group_name = _target_name(target_group_name, "钉钉群", 200)
    resolved_robot_name = _target_name(robot_name, "钉钉机器人", 160)
    if group_name != APPROVED_GROUP_NAME or resolved_robot_name != APPROVED_ROBOT_NAME:
        raise InventoryApiError(
            f"备货群消息只允许由“{APPROVED_ROBOT_NAME}”发送到“{APPROVED_GROUP_NAME}”",
            code="conflict",
            status=409,
        )
    plans = _load_plans(plan_ids)
    message, buyers = _message(plans)
    if dry_run:
        token_payload: dict[str, object] = {
            "planIds": sorted(plan_ids),
            "targetGroupName": group_name,
            "robotName": resolved_robot_name,
            "message": message,
            "buyerNames": buyers,
            "dryRun": True,
        }
        if chunk_suffix:
            token_payload["chunkSuffix"] = chunk_suffix
        preview_token = hashlib.sha256(
            json.dumps(token_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        result: dict[str, object] = {
            "ok": True,
            "status": "dry_run",
            "dryRun": True,
            "planIds": plan_ids,
            "planCount": len(plans),
            "targetGroupName": group_name,
            "robotName": resolved_robot_name,
            "buyerNames": buyers,
            "message": message,
            "messageSha256": hashlib.sha256(message.encode("utf-8")).hexdigest(),
            "previewToken": preview_token,
        }
        if chunk_suffix:
            result["chunkSuffix"] = chunk_suffix
        return result
    stage = "failed"
    try:
        active_gateway = gateway or DingTalkGroupGateway()
        preview = build_group_preview(
            plan_ids, group_name, resolved_robot_name, gateway=active_gateway, chunk_suffix=chunk_suffix,
        )
        if not sync_already_done:
            for plan_id in preview["planIds"]:
                sync_replenishment_plan(str(plan_id), actor_email)
        stage = "uncertain"
        delivered = _deliver_preview(preview, actor_email, active_gateway)
    except Exception as error:
        if not sync_already_done:
            raise
        # The caller has already committed the plans: report the notice, do not undo the answer.
        logger.warning("buyer_notification_failed stage=%s error=%s", stage, type(error).__name__)
        delivered = {
            "ok": False,
            "status": stage,
            "error": str(error) if isinstance(error, InventoryApiError) else "钉钉群通知失败",
            "planIds": plan_ids,
            "planCount": len(plans),
            "targetGroupName": group_name,
            "robotName": resolved_robot_name,
            "buyerNames": buyers,
        }
    if chunk_suffix:
        delivered["chunkSuffix"] = chunk_suffix
    return delivered
