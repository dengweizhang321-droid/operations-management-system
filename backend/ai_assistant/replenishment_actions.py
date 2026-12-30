"""“新建备货计划并提交审批”的钉钉那一半：写摘要、确认后交给库存服务、回话和通知。

建计划、写备货表、发起审批、发群都在库存写入服务里做，这里只通过内部接口调用。
只能在和机器人的私聊里下达和确认：结果、提醒都回到同一个私聊。
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
import re
from zoneinfo import ZoneInfo

from django.utils import timezone

from inventory.replenishment_image import page_count
from inventory.replenishment_submit import MAX_ROWS as MAX_SUBMIT_ITEMS
from inventory.replenishment_table import switches

from . import models as m
from .policy import AiError, digest, dingtalk_colleague_scope, mutation


SUBMIT = "submit_replenishment"
FOLLOWUP = "replenishment_followup"
ACTIONS = (SUBMIT, FOLLOWUP)
PATH = "/api/inventory/replenishment/submissions"
DEFAULT_WAREHOUSE = "广东仓"
DEFAULT_DEPARTMENT = "志高项目组"
DEFAULT_PLAN_TYPE = "常规备货"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PRIVATE_ONLY = "备货提交审批只能在和志高助手的钉钉私聊里下达和确认"
REPLY_WORDS = {
    "继续": "continue", "已经发起了": "declared", "已发起": "declared",
    "没有发起": "not_launched", "没发起": "not_launched", "重新出图": "rebuild",
    "群里有了": "group_sent", "群里没有": "group_missing",
}
# 带备货编号的几句（比对时空格已经去掉）。
_COMMANDS = (
    (re.compile(r"继续(备货\d{1,12}|\d{2}:\d{2}(?:-\d{1,2})?)"), "continue"),
    (re.compile(r"继续(\d{2})：(\d{2}(?:-\d{1,2})?)"), "continue"),
    (re.compile(r"(?:已经发起了|已发起)(备货\d{1,12})"), "declared"),
    (re.compile(r"没(?:有)?发起(备货\d{1,12})"), "not_launched"),
    (re.compile(r"群里有了(备货\d{1,12})"), "group_sent"),
    (re.compile(r"群里没有(备货\d{1,12})"), "group_missing"),
    (re.compile(r"通知采购(备货\d{1,12})?"), "notify"),
    (re.compile(r"重新提交(备货\d{1,12})"), "resubmit"),
    (re.compile(r"取消(备货\d{1,12})的计划"), "cancel_plans"),
)
_SENTENCE_END = "。．.！!～~"
_NOTICE_MARK = {"click": "👉 ", "completed": "📦 ", "stopped": "⚠️ ", "uncertain": "⚠️ ", "review": "⚠️ "}
# 每一项在全部行里都一样时只写一次。
_FIELDS = (
    ("buyer", "采购"), ("operatorName", "运营"), ("warehouse", "仓库"), ("department", "部门"),
    ("requiresInspection", "验货"), ("orderDate", "下单日期"), ("supplier", "供应商"), ("planType", "备货类型"),
    ("expectedArrivalDate", "预计到货日"), ("expectedConsumptionDays", "预计消耗天数"), ("notes", "备注"),
)
logger = logging.getLogger(__name__)


def _post(principal, payload: dict, *, timeout: int = 90, request_id: str | None = None) -> dict:
    from . import system_actions

    return system_actions._signed_request_json(
        "POST", system_actions._inventory_writer_base(), PATH, principal, payload=payload, request_id=request_id,
        timeout=timeout, error_code="replenishment_submission_failed", service_label="库存写入服务")


# -- 摘要 ------------------------------------------------------------------

def _bound_sender(principal) -> str:
    """出摘要时还拿不到发消息的人：账号只绑了一个钉钉用户时按它算。"""
    from . import action_drafts

    try:
        config = action_drafts._default_dingtalk_config_reader()()
        found = [item["senderId"] for item in config["bindings"] if item["ownerEmail"] == principal.email.lower()]
    except Exception:
        return ""
    return found[0] if len(found) == 1 else ""


def confirmer_for(row, principal, conversation_type: str, conversation_id: str) -> str:
    """确认这一步只认本人私聊；返回私聊里那个人的钉钉用户号。"""
    if row.source_channel != "dingtalk" or conversation_type != "1" or not conversation_id:
        raise AiError(f"{PRIVATE_ONLY}；这次没有执行", "access_denied", 403)
    _refuse_settled(json.loads(row.payload_json or "{}"), principal)
    sender = (m.AiDingTalkSession.objects
              .filter(conversation_type="1", external_conversation_id=conversation_id,
                      owner_email=principal.email.lower())
              .order_by("-created_at").values_list("sender_id", flat=True).first())
    return sender or ""


def _value(key: str, value) -> str:
    from .business_actions import _show

    if key == "requiresInspection":
        return "需验货" if value else "不验货"
    return _show(value)


def _shanghai_today() -> str:
    return timezone.now().astimezone(SHANGHAI).date().isoformat()


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def prepare_submit_rows(
    payload: dict,
    *,
    default_order_date: str | None = None,
) -> tuple[list[dict], list[tuple[str, object]], list[int]]:
    """Validate submit_replenishment payload, apply defaults, and freeze them into payload."""
    from . import business_actions, system_actions

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise business_actions._bad("请提供备货明细 items")
    if len(items) > MAX_SUBMIT_ITEMS:
        raise business_actions._bad(
            f"一次提交审批最多 {MAX_SUBMIT_ITEMS} 个品项，请分批下达或到页面操作"
        )
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or set(item) - business_actions._ITEM_KEYS:
            raise business_actions._bad(f"第 {index} 条备货明细含有无法识别的字段")
        code = business_actions._text(item, "productCode", 100)
        business_actions._quantity(item.get("plannedQuantity"), f"{code} ")

    today = (default_order_date or "").strip() or _shanghai_today()
    auto_filled: list[tuple[str, object]] = []

    for key, default_value in (
        ("warehouse", DEFAULT_WAREHOUSE),
        ("department", DEFAULT_DEPARTMENT),
        ("orderDate", today),
        ("planType", DEFAULT_PLAN_TYPE),
    ):
        top_supplied = _has_text(payload.get(key))
        used_default = False
        for item in items:
            if _has_text(item.get(key)):
                continue
            if key in item:
                item.pop(key, None)
            if not top_supplied:
                used_default = True
        if used_default:
            payload[key] = default_value
            auto_filled.append((key, default_value))
        elif top_supplied:
            payload[key] = str(payload[key]).strip()

    top_inspection = payload.get("requiresInspection")
    if top_inspection is not None and not isinstance(top_inspection, bool):
        raise business_actions._bad("requiresInspection 必须是布尔值")
    used_inspection_default = False
    for item in items:
        item_inspection = item.get("requiresInspection")
        if item_inspection is not None:
            if not isinstance(item_inspection, bool):
                raise business_actions._bad("requiresInspection 必须是布尔值")
            continue
        if "requiresInspection" in item:
            item.pop("requiresInspection", None)
        if top_inspection is None:
            used_inspection_default = True
    if used_inspection_default:
        payload["requiresInspection"] = False
        auto_filled.append(("requiresInspection", False))

    top_operator_supplied = _has_text(payload.get("operatorName"))
    missing_operator_indices: list[int] = []
    for index, item in enumerate(items):
        if _has_text(item.get("operatorName")):
            continue
        if "operatorName" in item:
            item.pop("operatorName", None)
        if not top_operator_supplied:
            missing_operator_indices.append(index)

    rows = system_actions.batch_plan_rows(payload, max_items=MAX_SUBMIT_ITEMS)
    return rows, auto_filled, missing_operator_indices


def _auto_fill_label(key: str, value: object) -> str:
    if key == "warehouse":
        return f"仓库 {value}"
    if key == "department":
        return f"部门 {value}"
    if key == "orderDate":
        return f"下单日期 {value}"
    if key == "planType":
        return f"备货类型 {value}"
    if key == "operatorName":
        return f"对应运营 {value}"
    if key == "requiresInspection":
        return "默认不验货" if not value else "默认需验货"
    return f"{key} {value}"


def submit_lines(payload: dict, principal, pins: dict | None) -> list[str]:
    from . import business_actions

    frozen_order_date = str((pins or {}).get("_frozenOrderDate") or "").strip() or None
    rows, auto_filled, missing_operator_indices = prepare_submit_rows(
        payload,
        default_order_date=frozen_order_date,
    )
    confirmer = (pins or {}).get("confirmerUserId") or _bound_sender(principal)
    preview = _post(principal, {
        "action": "preview", "rows": rows, "acknowledgeStale": payload.get("acknowledgeStale") is True,
        "allowRepeat": payload.get("allowRepeat") is True, "confirmerUserId": confirmer,
    })
    clean = business_actions._clean
    if not preview.get("ok"):
        problems = preview.get("problems") or ["库存服务没有说明原因"]
        shown = [clean(str(item)) for item in problems[:30]]
        if len(problems) > 30:
            shown.append(f"…（另有 {len(problems) - 30} 条问题，请修正后重试）")
        raise business_actions._bad("不能提交审批：\n" + "\n".join(shown))
    if pins is not None:
        pins["submission"] = {"contentSha256": preview["contentSha256"], "confirmerUserId": confirmer}

    facts = {(item["productCode"], item["warehouse"]): item for item in preview["rows"]}

    # Freeze operatorName resolved by inventory_writer from confirmerUserId into payload.
    if missing_operator_indices:
        resolved_operators: list[str] = []
        for idx in missing_operator_indices:
            row = rows[idx]
            fact = facts.get((row["productCode"], row["warehouse"])) or {}
            resolved_op = str(fact.get("operatorName") or "").strip()
            if resolved_op:
                row["operatorName"] = resolved_op
                resolved_operators.append(resolved_op)
        unique_ops = list(dict.fromkeys(resolved_operators))
        if len(unique_ops) == 1:
            payload["operatorName"] = unique_ops[0]
            auto_filled.append(("operatorName", unique_ops[0]))
        elif unique_ops:
            raw_items = payload.get("items") or []
            for idx in missing_operator_indices:
                if idx < len(raw_items) and isinstance(raw_items[idx], dict):
                    raw_items[idx]["operatorName"] = rows[idx]["operatorName"]
            auto_filled.append(("operatorName", "、".join(unique_ops)))

    preview_auto_by_key: dict[tuple[str, str], dict[str, object]] = {}
    sales_zero_codes: list[str] = []
    brand_default_entries: list[tuple[str, str]] = []
    for entry in preview.get("autoFilled") or []:
        if not isinstance(entry, dict):
            continue
        code = str(entry.get("productCode") or "")
        wh = str(entry.get("warehouse") or "")
        fields_list = [str(f) for f in (entry.get("fields") or [])]
        values_map = entry.get("values") if isinstance(entry.get("values"), dict) else {}
        preview_auto_by_key[(code, wh)] = {"fields": set(fields_list), "values": values_map}
        if "sales30dQuantity" in fields_list and code not in sales_zero_codes:
            sales_zero_codes.append(code)
        if "brand" in fields_list:
            brand_val = str(values_map.get("brand") or (facts.get((code, wh)) or {}).get("brand") or "志高")
            brand_default_entries.append((code, brand_val))

    detail = {}
    for row in rows:
        key = (row["productCode"], row["warehouse"])
        fact = facts[key]
        detail[key] = {
            **row,
            "productName": fact["productName"],
            "supplier": fact["supplier"],
            "brand": fact.get("brand"),
            "sales30dQuantity": fact.get("sales30dQuantity"),
            "_previewAuto": preview_auto_by_key.get(key) or {"fields": set(), "values": {}},
        }
    values = list(detail.values())
    common = [(key, label) for key, label in _FIELDS
              if values[0].get(key) not in (None, "") and len({str(row.get(key)) for row in values}) == 1]
    shared = {key for key, _label in common}

    _ROW_BUSINESS_FIELDS = ("planType", "orderDate", "expectedArrivalDate", "expectedConsumptionDays")

    def _norm_field(val: object) -> str:
        return "" if val is None else str(val).strip()

    field_modes: dict[str, str] = {}
    for field in _ROW_BUSINESS_FIELDS:
        counts: dict[str, int] = {}
        for row in values:
            norm = _norm_field(row.get(field))
            counts[norm] = counts.get(norm, 0) + 1
        if counts:
            field_modes[field] = max(counts.items(), key=lambda item: (item[1], item[0] == ""))[0]

    def _is_anomalous_row(row: dict) -> bool:
        if "notes" not in shared and bool(str(row.get("notes") or "").strip()):
            return True
        for field in _ROW_BUSINESS_FIELDS:
            if field not in shared and _norm_field(row.get(field)) != field_modes.get(field, ""):
                return True
        return False

    def _extra_parts(row: dict, *, skip_fields: set[str] | None = None) -> list[str]:
        skip = shared if skip_fields is None else skip_fields
        parts: list[str] = []
        for key, label in _FIELDS:
            if key in skip or key == "supplier":
                continue
            val = row.get(key)
            if val not in (None, ""):
                parts.append(f"{label} {_value(key, val)}")
            elif key in _ROW_BUSINESS_FIELDS and _norm_field(val) != field_modes.get(key, ""):
                parts.append(f"{label} （空）")
        row_auto_fields = row.get("_previewAuto", {}).get("fields") or set()
        if "brand" in row_auto_fields:
            brand_shown = clean(str(row.get("brand") or "志高"))
            parts.append(f"品牌 {brand_shown}（默认）")
        if "sales30dQuantity" in row_auto_fields:
            parts.append("近30天销量 0（无记录按0）")
        return parts

    def line(row: dict) -> str:
        parts = _extra_parts(row)
        extra = "".join(f"｜{part}" for part in parts)
        return (f"  {clean(row['productCode'])} {clean(row['productName'])}｜{row['plannedQuantity']} 件{extra}")

    def _compact_extra(row: dict, *, extra_shared: set[str] | None = None) -> str:
        parts = _extra_parts(row, skip_fields=extra_shared)
        return ("（" + "；".join(parts) + "）") if parts else ""

    def _fold_code_list(codes: list[str], *, max_items: int = 6, max_chars: int = 100) -> str:
        cleaned = [clean(str(item)) for item in codes]
        if not cleaned:
            return ""
        joined = "、".join(cleaned)
        if len(cleaned) <= 8 and len(joined) <= max_chars:
            return joined
        kept: list[str] = []
        for item in cleaned[:max_items]:
            candidate = "、".join([*kept, item])
            if kept and len(candidate) > max_chars:
                break
            if not kept and len(item) > max_chars:
                kept.append(item[:max_chars - 1] + "…")
                break
            kept.append(item)
        if len(kept) < len(cleaned):
            return f"{'、'.join(kept)} 等 {len(cleaned)} 款"
        return "、".join(kept)

    def _fold_notices(items_list: list, *, max_items: int = 6, max_chars: int = 260) -> str:
        cleaned = [clean(str(item)) for item in items_list]
        if not cleaned:
            return ""
        if len(cleaned) <= max_items and len("；".join(cleaned)) <= max_chars:
            return "；".join(cleaned)
        kept: list[str] = []
        for item in cleaned[:max_items]:
            candidate = "；".join([*kept, item])
            if kept and len(candidate) > max_chars:
                break
            if not kept and len(item) > max_chars:
                kept.append(item[:max_chars - 1] + "…")
                break
            kept.append(item)
        if len(kept) < len(cleaned):
            return f"{'；'.join(kept)} 等共 {len(cleaned)} 项"
        return "；".join(kept)

    auto_parts = [clean(_auto_fill_label(key, val)) for key, val in auto_filled]
    if sales_zero_codes:
        if len(sales_zero_codes) == len(values):
            auto_parts.append("近30天销量无记录→按0填入")
        else:
            auto_parts.append(f"{_fold_code_list(sales_zero_codes)} 近30天销量无记录→按0填入")
    if brand_default_entries:
        default_brand = clean(brand_default_entries[0][1])
        brand_codes = [code for code, _ in brand_default_entries]
        if len(brand_codes) == len(values):
            auto_parts.append(f"ERP品牌为空→默认填{default_brand}")
        else:
            auto_parts.append(f"{_fold_code_list(brand_codes)} ERP品牌为空→默认填{default_brand}")

    approvals, total = preview["approvals"], preview["totalQuantity"]
    head_lines = [
        f"影响：新建 {len(values)} 条计划 → 写进备货表 → 发起 {len(approvals)} 张审批 → 发 1 条群消息。"
        "审批和群消息发出后，系统收不回。",
        "注意：发群时审批还没通过。之后被驳回，群消息也收不回。",
        f"数量：{len(values)} 个货品，共 {total} 件",
    ]
    if auto_parts:
        head_lines.append("自动补齐：" + "；".join(auto_parts))
    if preview.get("repeats"):
        head_lines.append(
            "⚠️ 这些货品已经备过（提交过审批或已有确认的计划），确认后会再备一次，数量加在一起："
            + _fold_notices(preview["repeats"])
        )
    if preview.get("reminders"):
        head_lines.append("提醒：" + _fold_notices(preview["reminders"]))

    def _approval_split_dims(approval: dict) -> str:
        first_code = (approval.get("productCodes") or [""])[0]
        first_row = detail.get((first_code, approval["warehouse"])) or {}
        dims: list[str] = []
        buyer_val = approval.get("buyer") or first_row.get("buyer")
        if "buyer" not in shared and buyer_val:
            dims.append(f"采购 {clean(str(buyer_val))}")
        wh_val = approval.get("warehouse") or first_row.get("warehouse")
        if "warehouse" not in shared and wh_val:
            dims.append(clean(str(wh_val)))
        dept_val = approval.get("department") or first_row.get("department")
        if "department" not in shared and dept_val:
            dims.append(clean(str(dept_val)))
        if "requiresInspection" not in shared:
            insp_val = (
                approval["requiresInspection"] if "requiresInspection" in approval
                else first_row.get("requiresInspection")
            )
            if insp_val is not None:
                dims.append("需验货" if insp_val else "不验货")
        return f"（{'、'.join(dims)}）" if dims else ""

    def _build_tail_lines(*, compact: bool = False) -> list[str]:
        out: list[str] = []
        if common:
            out.append("每条相同：" + "；".join(f"{label} {_value(key, values[0][key])}" for key, label in common))
        out.append(f"发起审批：{len(approvals)} 张")
        for index, approval in enumerate(approvals, start=1):
            count, operator = approval["count"], clean(approval["operator"])
            pics = page_count(count)
            supplier_label = clean(str(approval.get("supplier") or ""))
            split_dims = _approval_split_dims(approval)
            if compact:
                pic_short = f"{pics}图" if pics else "不附图"
                who_short = f"系统({operator})" if approval["mode"] == "system" else f"自点({operator})"
                out.append(
                    f"  第{index}张：{supplier_label}{split_dims}，{count}款{approval['quantity']}件，"
                    f"{pic_short}，{who_short}"
                )
            else:
                pictures = (f"全部明细做成 {pics} 张图附上" if pics else "只有一个货品，不附图")
                who = (f"发起人 {operator}（就是你本人），由系统发起" if approval["mode"] == "system"
                       else f"发起人 {operator}，要本人在备货表点“备货流程发起”")
                out.append(
                    f"  第 {index} 张：{supplier_label}{split_dims}，{count} 个货品，{approval['quantity']} 件。"
                    f"用 {clean(approval['mainProductCode'])} 这一行发起，{pictures}。{who}"
                )
        group = preview["group"]
        raw_mentions = ["@" + clean(name) for name in group["mentions"]]
        if compact and len(raw_mentions) > 8:
            mentions = f"{'、'.join(raw_mentions[:6])} 等 {len(raw_mentions)} 人"
        else:
            mentions = "、".join(raw_mentions)
        if compact:
            out.append(f"发群消息：1 条（发到「{group['name']}」，{mentions}，审批发起后马上发）")
        else:
            out.append(
                f"发群消息：1 条，审批发起后马上发，不等通过。由「{group['robot']}」发到「{group['name']}」，{mentions}。"
                "内容是上面的清单，按采购和工厂分段，末尾写“审批中，通过后再下单”"
            )
        return out

    tail_lines = _build_tail_lines(compact=False)
    compact_tail_lines = _build_tail_lines(compact=True)

    def _supplier_buckets(approval: dict) -> list[tuple[str, list[dict]]]:
        buckets: dict[str, list[dict]] = {}
        for code in approval["productCodes"]:
            row = detail[code, approval["warehouse"]]
            sup = str(row.get("supplier") or approval.get("supplier") or "")
            buckets.setdefault(sup, []).append(row)
        return list(buckets.items())

    summary_limit = business_actions._limits.get()["summary"]
    facts_digest = digest({"contentSha256": preview["contentSha256"], "rows": preview["rows"]})[:12]

    # 档 1（默认）：逐行明细；跨供应商或多审批按供应商分组标题输出
    tier1_body: list[str] = []
    show_supplier_heading = ("supplier" not in shared) or len(approvals) > 1
    for approval in approvals:
        if show_supplier_heading:
            for sup, sup_rows in _supplier_buckets(approval):
                tier1_body.append(f"{clean(sup)}：")
                tier1_body.extend(line(row) for row in sup_rows)
        else:
            tier1_body.extend(line(detail[code, approval["warehouse"]]) for code in approval["productCodes"])
    tier1_lines = [*head_lines, *tier1_body, *tail_lines]
    if len("\n".join(tier1_lines)) <= summary_limit:
        return tier1_lines

    # 档 2（全量紧凑）：按供应商分段全量列出全部货品，异动字段与备注原样保留
    def _wrap_supplier_tokens(prefix: str, tokens: list[str], *, width: int = 72) -> list[str]:
        out: list[str] = []
        current = ""
        for idx, token in enumerate(tokens):
            if idx == 0:
                current = f"{prefix}{token}"
            elif len(current) + 1 + len(token) <= width:
                current = f"{current}、{token}"
            else:
                out.append(current)
                current = f"    {token}"
        if current:
            out.append(current)
        return out

    tier2_body: list[str] = []
    for approval in approvals:
        for sup, sup_rows in _supplier_buckets(approval):
            qty_sum = sum(int(row["plannedQuantity"]) for row in sup_rows)
            prefix = f"  ▸ {clean(sup)}（{len(sup_rows)} 款，{qty_sum} 件）："
            tokens = [
                f"{clean(row['productCode'])}×{row['plannedQuantity']}{_compact_extra(row)}"
                for row in sup_rows
            ]
            tier2_body.extend(_wrap_supplier_tokens(prefix, tokens))
    tier2_body.append(f"明细核验：全部 {len(values)} 款已锁定（核验码 {facts_digest}）")
    tier2_lines = [*head_lines, *tier2_body, *tail_lines]
    if len("\n".join(tier2_lines)) <= summary_limit:
        return tier2_lines

    # 档 3（超大规模摘要）：所有异动行（含非共享人工 notes 及偏离众数的业务字段行）禁止折叠；
    # 其余普通行按供应商收敛（先二分可见款数 K，再二分可见供应商数，再紧凑尾注），确保无异动 300 款恒 <= summary_limit。
    anomalous_lines: list[str] = []
    plain_buckets: list[tuple[str, list[dict]]] = []
    for approval in approvals:
        for sup, sup_rows in _supplier_buckets(approval):
            plain_here: list[dict] = []
            for row in sup_rows:
                if _is_anomalous_row(row):
                    anomalous_lines.append(line(row))
                else:
                    plain_here.append(row)
            if plain_here:
                plain_buckets.append((sup, plain_here))

    plain_mode_keys: set[str] = set()
    plain_mode_lines: list[str] = []
    if plain_buckets:
        sample_plain = plain_buckets[0][1][0]
        mode_parts: list[str] = []
        for key, label in _FIELDS:
            if key in _ROW_BUSINESS_FIELDS and key not in shared and field_modes.get(key, "") != "":
                plain_mode_keys.add(key)
                mode_parts.append(f"{label} {_value(key, sample_plain.get(key))}")
        if mode_parts:
            plain_mode_lines.append("其余普通货品相同：" + "；".join(mode_parts))
    plain_skip = shared | plain_mode_keys

    verify_line = (
        f"明细核验：共 {len(values)} 款 {total} 件已全量校验锁定（核验码 {facts_digest}），"
        "确认后全部写入备货表并生成审批附图"
    )
    plain_sup_total = len({sup for sup, _ in plain_buckets})
    plain_row_total = sum(len(rows_) for _, rows_ in plain_buckets)
    plain_qty_total = sum(int(r["plannedQuantity"]) for _, rows_ in plain_buckets for r in rows_)

    def _build_tier3(
        k: int, *, supplier_cap: int, active_tail: list[str], show_first_code: bool = True,
    ) -> list[str]:
        body = [*anomalous_lines, *plain_mode_lines]
        if plain_buckets:
            if supplier_cap <= 0:
                body.append(f"  ▸ 共 {plain_sup_total} 家供应商，{plain_row_total} 个货品，{plain_qty_total} 件")
            else:
                shown = plain_buckets[:supplier_cap]
                hidden = plain_buckets[supplier_cap:]
                for sup, sup_rows in shown:
                    qty_sum = sum(int(r["plannedQuantity"]) for r in sup_rows)
                    header = f"  ▸ {clean(sup)}（{len(sup_rows)} 款，{qty_sum} 件）"
                    if k > 0 and len(sup_rows) <= k + 1:
                        tokens = [
                            f"{clean(r['productCode'])}×{r['plannedQuantity']}{_compact_extra(r, extra_shared=plain_skip)}"
                            for r in sup_rows
                        ]
                        body.append(f"{header}：{'、'.join(tokens)}")
                    elif k >= 1:
                        head_tokens = "、".join(
                            f"{clean(r['productCode'])}×{r['plannedQuantity']}{_compact_extra(r, extra_shared=plain_skip)}"
                            for r in sup_rows[:k]
                        )
                        last = sup_rows[-1]
                        last_token = (
                            f"{clean(last['productCode'])}×{last['plannedQuantity']}"
                            f"{_compact_extra(last, extra_shared=plain_skip)}"
                        )
                        body.append(f"{header}：{head_tokens} … {last_token}（本厂共 {len(sup_rows)} 款）")
                    elif show_first_code:
                        first = sup_rows[0]
                        body.append(f"{header}：{clean(first['productCode'])} 等 {len(sup_rows)} 款")
                    else:
                        body.append(header)
                if hidden:
                    body.append(
                        f"  ▸ 另有 {len(hidden)} 家供应商（共 {sum(len(rows_) for _, rows_ in hidden)} 款，"
                        f"{sum(int(r['plannedQuantity']) for _, rows_ in hidden for r in rows_)} 件）"
                    )
        body.append(verify_line)
        return [*head_lines, *body, *active_tail]

    def _fit_tier3(active_tail: list[str]) -> list[str] | None:
        if not plain_buckets:
            cand = _build_tier3(0, supplier_cap=0, active_tail=active_tail)
            return cand if len("\n".join(cand)) <= summary_limit else None
        initial_cap = len(plain_buckets) if len(plain_buckets) <= 12 else 10
        max_len = max(len(rows_) for _, rows_ in plain_buckets[:initial_cap])
        # 1) 优先在默认供应商数下二分最大可见款数 K
        lo, hi = 1, max(1, max_len - 1)
        best: list[str] | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _build_tier3(mid, supplier_cap=initial_cap, active_tail=active_tail)
            if len("\n".join(cand)) <= summary_limit:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best
        # 2) k=0 且二分收敛展示的供应商桶数（先带首款编码，再省首款编码）
        for show_code in (True, False):
            lo_s, hi_s = 1, initial_cap
            best_s: list[str] | None = None
            while lo_s <= hi_s:
                mid_s = (lo_s + hi_s) // 2
                cand = _build_tier3(0, supplier_cap=mid_s, active_tail=active_tail, show_first_code=show_code)
                if len("\n".join(cand)) <= summary_limit:
                    best_s = cand
                    lo_s = mid_s + 1
                else:
                    hi_s = mid_s - 1
            if best_s is not None:
                return best_s
        # 3) 仅保留一行普通供应商总汇
        cand_zero = _build_tier3(0, supplier_cap=0, active_tail=active_tail)
        return cand_zero if len("\n".join(cand_zero)) <= summary_limit else None

    for active_tail in (tail_lines, compact_tail_lines):
        if fitted := _fit_tier3(active_tail):
            return fitted
    # 若因异动行（如大量长人工 notes）撑爆 1800 字，原样返回交由 _describe 400 拒单；绝不截断异动行
    return _build_tier3(0, supplier_cap=0, active_tail=compact_tail_lines)


def _followup(payload: dict, principal) -> dict:
    return _post(principal, {
        "action": "followup", "step": str(payload.get("step") or ""), "approvalId": payload.get("approvalId")})


def _refuse_settled(payload: dict, principal) -> None:
    """补发的确认码：群消息已经另有结论时直接说清楚，别让他以为等一会儿还能确认。"""
    if payload.get("subAction") != FOLLOWUP or payload.get("step") != "resend_group":
        return
    try:
        closed = _followup(payload, principal).get("closed")
    except AiError:
        return  # 读不到的照原来的路走
    if closed:
        raise AiError(str(closed), "conflict", 409)


def followup_lines(payload: dict, principal) -> list[str]:
    from .business_actions import _clean

    answered = _followup(payload, principal)
    return [_clean(str(line)) if not str(line).startswith("  ") else "  " + _clean(str(line).strip())
            for line in answered["lines"]]


# -- 执行和结果 -------------------------------------------------------------

def execute(payload: dict, principal, *, request_id: str | None, pins: dict | None) -> dict:
    from . import system_actions

    if payload.get("subAction") == FOLLOWUP:
        answered = _post(
            principal, {"action": "followupRun", "step": payload["step"], "approvalId": payload["approvalId"],
                        "sourceKey": request_id or ""},
            timeout=150, request_id=system_actions._sub_request_id(request_id, "inv-follow"))
        return {"ok": True, "subAction": FOLLOWUP, "text": answered["text"]}
    approved = (pins or {}).get("submission")
    if not approved or not request_id:
        raise AiError("这张草稿没有经过内容核对，本次没有执行", "conflict", 409)
    result = _post(principal, {
        "action": "submit", "rows": system_actions.batch_plan_rows(payload, max_items=MAX_SUBMIT_ITEMS),
        "acknowledgeStale": payload.get("acknowledgeStale") is True,
        "allowRepeat": payload.get("allowRepeat") is True,
        "confirmerUserId": approved["confirmerUserId"], "confirmerName": "",
        "sourceKey": request_id, "contentSha256": approved["contentSha256"],
    }, timeout=150, request_id=system_actions._sub_request_id(request_id, "inv-submit"))
    return {"ok": True, "subAction": SUBMIT, "submissionId": result.get("submissionId"),
            "planIds": result.get("planIds") or [], "importedCount": result.get("importedCount")}


def source_key(draft_id: str) -> str:
    """和执行时给库存服务的来源标识一致。"""
    return f"ai-act-{draft_id[:96]}"


def status(draft_id: str, principal) -> dict:
    return _post(principal, {"action": "status", "sourceKey": source_key(draft_id)}, timeout=15)


def confirmed_reply(item: dict, code: str, result: dict, principal) -> str:
    """确认码回过去之后说的话；不是这类动作返回空串。"""
    receipt = item.get("receipt") if isinstance(item.get("receipt"), dict) else {}
    done = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
    action = done.get("subAction")
    if action == FOLLOWUP:
        return str(done.get("text") or "已处理")
    if action != SUBMIT:
        return ""
    if result.get("replayed"):
        try:
            found = status(item["id"], principal)
        except AiError:
            return f"这次备货已经确认过了（确认码 {code}），没有再做一遍。"
        return str(found.get("text") or "这次备货已经确认过了，没有再做一遍。")
    plan_ids = done.get("planIds") or []
    if isinstance(plan_ids, list) and len(plan_ids) > 40:
        return f"已开始（共 {len(plan_ids)} 个货品，同步备货表与出图需要较长时间，完成后在这里告诉你）。（确认码 {code}）"
    return f"已开始，做完在这里告诉你，大约几分钟。（确认码 {code}）"


# -- 私聊里的几句话 ---------------------------------------------------------

def _understood(prompt: str) -> tuple[str, str]:
    """（回话的意思, 备货编号）；不是这几句返回两个空串。"""
    said = re.sub(r"\s+", "", prompt or "").rstrip(_SENTENCE_END)
    if word := REPLY_WORDS.get(said):
        return word, ""
    for pattern, word in _COMMANDS:
        if matched := pattern.fullmatch(said):
            return word, ":".join(part for part in matched.groups() if part)
    return "", ""


# -- “再备一次”只认本人这一句里明说的 --------------------------------------

# 只认得出的才放行：整个小句除了“再备一次／一批”，只剩货号、件数和几个客套、指代的词。
_QUOTED = re.compile(
    r"“[^”]*”|\"[^\"]*\"|「[^」]*」|『[^』]*』|‘[^’]*’|'[^']*'|《[^》]*》|（[^）]*）|\([^)]*\)|【[^】]*】")
_FILLER = (r"(?:那就|那|请|麻烦你?|帮我|我们|我|还是|还|就是|就|确实|确认|确定|明确|是|要|需要|各|给|把|这个|这批|货品|货"
           r"|[A-Za-z0-9][A-Za-z0-9\-_/.]*|[、和件台套个箱])*")
_AGAIN = re.compile(
    _FILLER + r"再(?:给|把)?" + _FILLER + r"备(?:一次|一批)" + _FILLER + r"(?:吧|啊|哈)?(?:提交审批)?")
# 任何一个小句里出现这些，整句都不算：在收回、在设条件、在照抄系统的提示。
_TAKEN_BACK = re.compile(
    r"请在指令里|请回复|算了|作废|先别|先不|取消|不要了|不用了|通知$|^(不要|不用|别)$|^如果|^要是|^假如|^万一"
    # 反审第 18 轮：逗号另起一句的问句、收回、条件和转述。
    r"|吗$|行不行|好不好|对不对|怎么|怎样|什么意思|错了|再想想|开玩笑|觉得|还是等|^等(到|我|通)|到货|下个?[月周]"
    r"|明天|以后|^(不|不能|不行|不对|不需要|没说要)$|^别给|原话|老板|让我|^要不$|^或者")
_RELAYED = re.compile(r"(说|讲|问|写道|回复|发|发来|要求)[：:，,]|^[^，。]{1,8}[：:]")  # 在转述别人的话


def said_again(words: str) -> bool:
    """这句话是不是本人明说要再备一次。拿不准一律不算，让他照提示回“再备一次”。"""
    if re.search(r"^\s*>", words or "", re.M):
        return False
    text = re.sub(r"\s+", "", _QUOTED.sub("＃", words or ""))
    if _RELAYED.search(text) or "？" in text or "?" in text:
        return False
    clauses = [clause for clause in re.split(r"[，,。！!；;：:、\n]", text) if clause]
    if any(_TAKEN_BACK.search(clause) for clause in clauses):
        return False
    return any(_AGAIN.fullmatch(clause) for clause in clauses)


def _words_of(principal) -> str:
    """这个人在私聊里正在处理的那一句原话；认不准是哪一句时返回空。"""
    from .dingtalk_models import AiDingTalkReceipt

    rows = list(AiDingTalkReceipt.objects.filter(
        status="running", session__owner_email__iexact=principal.email, session__conversation_type="1",
    ).values_list("prompt", "attachments_json")[:2])
    if len(rows) != 1 or "not_typed" in rows[0][1]:
        return ""
    return rows[0][0]


def drop_unsaid_repeat(payload, principal):
    """模型自己带上的“再备一次”不认：原话里没明说就去掉。建草稿时查一次。"""
    if not isinstance(payload, dict) or payload.get("subAction") != SUBMIT or payload.get("allowRepeat") is not True:
        return payload
    if said_again(_words_of(principal)):
        return payload
    return {key: value for key, value in payload.items() if key != "allowRepeat"}


def why_code_only(payload: dict) -> str:
    step = payload.get("step") if payload.get("subAction") == FOLLOWUP else ""
    if step in {"notify_purchase", "resend_group"}:
        return "它会发群消息"
    if step == "cancel_plans":
        return "它一次取消整张审批的计划"
    return "它会发起审批、发群消息"


def handle_reply(receipt, principal, session) -> str | None:
    """“继续”“已经发起了”等。没有等着的事时返回 None，按普通聊天处理。返回的文字已排好版。"""
    from . import action_drafts, business_actions, dingtalk_display
    from .project_models import AiConfirmedActionDraft

    if session.conversation_type != "1" or receipt.attachments_json != "[]":
        return None
    word, number = _understood(receipt.prompt)
    if not word or principal.role != "admin" or principal.scope is not None or not switches()["enabled"]:
        return None
    try:
        answered = _post(
            principal, {"action": "reply", "word": word, **({"number": number} if number else {})}, timeout=60)
    except AiError as error:
        return f"⚠️ 这次没有处理：{dingtalk_display.chat_lines(str(error))}"
    if not answered.get("handled"):
        return None
    text = dingtalk_display.chat_lines(str(answered["text"]))
    followup = answered.get("followup")
    if not followup:
        return text
    try:
        item = action_drafts.create_draft({
            "actionKind": "inventory_plan_action", "title": "备货审批后续", "sourceChannel": "dingtalk",
            "payload": {"subAction": FOLLOWUP, "step": followup["step"], "approvalId": followup["approvalId"]},
        }, principal)["item"]
    except AiError as error:
        return f"{text}\n\n⚠️ 这次没能出确认摘要：{dingtalk_display.chat_lines(str(error))}"
    business_actions.bind_conversation(item["id"], session.external_conversation_id, principal)
    row = AiConfirmedActionDraft.objects.get(id=item["id"])
    return text + dingtalk_display.business_block(row, "", False)


# -- 后台做完之后告诉确认人 -------------------------------------------------

def queue_notice(notice: dict, config: dict) -> bool:
    """放进机器人的发送队列，发回下单的那个私聊。放进去了（或早已放过）返回 True。"""
    from .dingtalk import guard, plain_reply
    from .dingtalk_display import chat_lines, paragraphs
    from .project_models import AiConfirmedActionDraft

    key = str(notice.get("sourceKey") or "")
    row = AiConfirmedActionDraft.objects.filter(id=key.removeprefix("ai-act-")).first()
    if not key.startswith("ai-act-") or row is None:
        return False
    conversation = str(json.loads(row.payload_json or "{}").get("sourceConversationId") or "")
    session = (m.AiDingTalkSession.objects.filter(
        conversation_type="1", external_conversation_id=conversation, owner_email=row.owner_email,
        config_digest=digest(config),
    ).order_by("-created_at").first())
    if session is None:
        return False  # 配置变过，等这个人下一次发消息建出新会话再送
    identifier = digest(["replenishment-notice", notice["submissionId"], notice["seq"]])
    message = paragraphs(chat_lines(plain_reply(_NOTICE_MARK.get(notice.get("kind"), "") + str(notice["text"]))))
    with dingtalk_colleague_scope(), mutation(guard(session, config)):
        m.AiDingTalkReceipt.objects.get_or_create(pk=identifier, defaults={
            "session": session, "payload_digest": identifier, "prompt": "", "reply": message,
            "status": "ready", "ack_status": "sent",
        })
    return True
