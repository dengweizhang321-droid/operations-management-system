"""Automated DingTalk @me group mention archiver into TERUISI Workflow Tasks (运营事务).

Security & reliability guarantees:
- Strictly restricted to human L1 unscoped admin (`work_trace_bridge.require_human_l1_admin`).
- Fails closed whenever `trace.dingtalk_mentions` reports `complete != True` or any mention lacks `openMessageId`.
- Dual-layer idempotency: filters existing `[钉钉来源ID:<openMessageId>]` before LLM triage AND
  refreshes `/api/workflow/tasks` immediately before writing, deduplicating by both `openMessageId` and normalized title.
- Hard daily ceiling of `MAX_DAILY_CREATED_TASKS = 30` (never silently truncates; rejects with 409).
- Strict anti-hallucination verification: every `create` decision's `sourceMessageIds` must exist in `pendingMentions`.
- Every created workflow task is strictly verified via `GET /api/workflow/tasks?id=<taskId>` immediately after creation.
"""
from __future__ import annotations

from datetime import date, datetime
import json
import re
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import dingtalk, dws_bridge, system_actions, work_trace_bridge
from .policy import AiError, canonical

SHANGHAI = ZoneInfo("Asia/Shanghai")
MENTION_ARCHIVE_MODE = "dingtalk_mention_archive"
MAX_DAILY_CREATED_TASKS = 30

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SOURCE_ID_RE = re.compile(r"\[钉钉来源ID:([^\]]+)\]")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*$", re.DOTALL | re.IGNORECASE)
_VALID_PRIORITIES = frozenset({"high", "normal", "low"})
_GENERIC_OWNER_DISPLAY_NAMES = frozenset({"本地管理员", "系统管理员", "admin"})
MAX_LLM_FACTS_UTF8_BYTES = 140_000

MENTION_ARCHIVE_SYSTEM_PROMPT = """你正在执行「钉钉群聊 @我 事项自动归档至运营事务」筛选任务。必须严格基于本轮 `<verified_monitor_facts>` 中 `pendingMentions` 列表逐条判断，并**只输出一个合法纯 JSON 对象**（不要输出任何 Markdown 解释文字、前后寒暄或额外文本）。

【筛选与合并规则】
1. 保留并创建（`action: "create"`）：明确分配、要求推进、交付、核对、跟进、审批/决策或带有明确目标/期限的可执行工作事项。
2. 跳过（`action: "skip"`）：空 @、单纯确认（收到/好的/OK/明白）、表情/致谢、闲聊、要求立刻到场/当面沟通/接电话等即时呼叫、以及没有可执行后续动作的纯回复。
3. 合并同一事项：若 `pendingMentions` 中多条消息指向同一具体事项（含后续补充或确认），必须合并为 1 条 `create` 决策，并将涉及的所有 `openMessageId` 一并填入 `sourceMessageIds` 数组；绝不重复建多条相似任务。
4. 避重参考：对照 `existingTitlesSample` 中已存在的运营事务标题，若语义上明显与已有事务完全重复且无新事项，可标记 `skip` 并说明原因。
5. 字段硬约束：
   - `sourceMessageIds`：必须严格原样引用 `pendingMentions` 中真实存在的 `openMessageId`，严禁编造或改写 ID；
   - `title`：简洁清晰的工作事项标题（不超过 80 字）；
   - `workContent`：精炼描述任务背景、交付要求与关键信息（不含手机号、密钥、Token 等敏感信息）；
   - `category`：默认 `"工作计划"`（可按业务归类如 `"店铺运营"`、`"备货供应"`、`"系统研发"`、`"售后协同"`）；
   - `owner`：默认使用 `ownerDisplayName`（若消息明确指定其他跟进人可按实填姓名）；
   - `shopName`：仅在消息内容中**明确且可精确识别**具体店铺名称时填写，不确定或未提及一律填 `""`（绝不猜测）；
   - `startDate` / `due`：仅允许 `"YYYY-MM-DD"` 或 `"待排期"`；未明确日期一律填 `"待排期"`，且 `due` 不得早于 `startDate`；
   - `priority`：仅允许 `"high"` / `"normal"` / `"low"`，默认 `"normal"`；仅当明确紧急/当日截止/重大风险时标 `"high"`。

【唯一允许的输出 JSON 格式】
{"decisions":[{"action":"create","sourceMessageIds":["msg_1"],"title":"...","workContent":"...","category":"工作计划","owner":"邓伟章","shopName":"","startDate":"待排期","due":"待排期","priority":"normal","reason":"明确要求推进的交付事项"},{"action":"skip","sourceMessageIds":["msg_2"],"reason":"单纯确认收到，无可执行后续"}]}"""


def _validate_date(value: str, label: str = "businessDate") -> str:
    cleaned = str(value or "").strip()
    if not _DATE_ONLY_RE.fullmatch(cleaned):
        raise AiError(f"{label} 必须为 YYYY-MM-DD 格式", "invalid_request", 400)
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as err:
        raise AiError(f"{label} 不是合法日历日期", "invalid_request", 400) from err
    if parsed.isoformat() != cleaned:
        raise AiError(f"{label} 不是合法日历日期", "invalid_request", 400)
    return cleaned


def _normalize_calendar_field(value: Any) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or cleaned == "待排期":
        return "待排期"
    if not _DATE_ONLY_RE.fullmatch(cleaned):
        return "待排期"
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError:
        return "待排期"
    return cleaned if parsed.isoformat() == cleaned else "待排期"


def _extract_source_ids_from_content(work_content: str) -> set[str]:
    found: set[str] = set()
    for match in _SOURCE_ID_RE.findall(str(work_content or "")):
        for token in re.split(r"[,，\s]+", match.strip()):
            tok = token.strip()
            if tok:
                found.add(tok)
    return found


def _shanghai_date_of_iso(raw_iso: Any) -> str:
    raw = str(raw_iso or "").strip()
    if not raw:
        return ""
    if _DATE_ONLY_RE.fullmatch(raw[:10]) and len(raw) == 10:
        return raw
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            return raw[:10]
        return dt.astimezone(SHANGHAI).date().isoformat()
    except ValueError:
        return raw[:10] if _DATE_ONLY_RE.fullmatch(raw[:10]) else ""


def _fetch_existing_workflow_tasks(principal, *, max_items: int = 1000) -> list[dict[str, Any]]:
    """Paginate GET /api/workflow/tasks via workflow reader (pageSize=100, up to 10 pages / 1000 items)."""
    page_size = 100
    max_pages = max(1, (max_items + page_size - 1) // page_size)
    collected: list[dict[str, Any]] = []
    for page_num in range(1, max_pages + 1):
        res = system_actions._signed_request_json(
            "GET",
            system_actions._workflow_reader_base(),
            "/api/workflow/tasks",
            principal,
            query=urlencode({"page": page_num, "pageSize": page_size}),
            error_code="workflow_tasks_read_failed",
            service_label="运营事务查询服务",
        )
        items = res.get("items")
        if not isinstance(items, list) or not items:
            break
        for item in items:
            if isinstance(item, dict):
                collected.append(item)
                if len(collected) >= max_items:
                    return collected
        pagination = res.get("pagination") if isinstance(res.get("pagination"), dict) else {}
        if pagination.get("truncated") is not True:
            break
    return collected


def _index_existing_tasks(
    tasks: list[dict[str, Any]],
    business_date: str,
) -> tuple[set[str], set[str], int, list[str]]:
    """Return (existing_msg_ids, existing_titles_norm, existing_today_mention_count, existing_titles_sample)."""
    today_sh = datetime.now(SHANGHAI).date().isoformat()
    existing_msg_ids: set[str] = set()
    existing_titles_norm: set[str] = set()
    existing_today_mention_count = 0
    titles_sample: list[str] = []

    for task in tasks:
        if not isinstance(task, dict):
            continue
        title = str(task.get("title") or "").strip()
        status = str(task.get("status") or "").strip()
        if title and status != "已完成":
            norm = title.lower()
            existing_titles_norm.add(norm)
            if len(titles_sample) < 60:
                titles_sample.append(title[:120])
        work_content = str(task.get("workContent") or "")
        msg_ids = _extract_source_ids_from_content(work_content)
        if msg_ids:
            existing_msg_ids.update(msg_ids)
            created_day = _shanghai_date_of_iso(task.get("createdAt"))
            if business_date in work_content or created_day == today_sh:
                existing_today_mention_count += 1

    return existing_msg_ids, existing_titles_norm, existing_today_mention_count, titles_sample


def collect_mention_candidates(
    principal,
    *,
    business_date: str,
    budget_seconds: int = 40,
) -> dict[str, Any]:
    """Collect DingTalk @me group mentions for `business_date` and filter already-archived items."""
    work_trace_bridge.require_human_l1_admin(principal)
    bdate = _validate_date(business_date, "businessDate")
    try:
        eff_budget = max(10, min(int(budget_seconds), 60))
    except (TypeError, ValueError):
        eff_budget = 40

    resp = dws_bridge.call_readonly(
        "trace.dingtalk_mentions",
        {"startDate": bdate, "endDate": bdate, "budgetSeconds": eff_budget},
        principal,
        timeout=min(50.0, float(eff_budget) + 8.0),
    )
    if not isinstance(resp, dict) or resp.get("ok") is False:
        err_msg = str(resp.get("message") or resp.get("error") or "钉钉 @我 扫描返回非成功状态") if isinstance(resp, dict) else "钉钉 @我 扫描返回格式无效"
        raise AiError(err_msg[:240], "mention_scan_incomplete", 502)

    result = resp.get("result") if isinstance(resp.get("result"), dict) else resp
    if result.get("complete") is not True:
        raise AiError(
            str(result.get("error") or "钉钉 @我 扫描未完整完成，已停止归档")[:240],
            "mention_scan_incomplete",
            502,
        )

    existing_tasks = _fetch_existing_workflow_tasks(principal)
    existing_msg_ids, _existing_titles_norm, existing_today_count, titles_sample = _index_existing_tasks(
        existing_tasks,
        bdate,
    )

    raw_mentions = result.get("mentions")
    if not isinstance(raw_mentions, list):
        raw_mentions = []

    already_existing_count = 0
    pending_mentions: list[dict[str, Any]] = []
    seen_pending_ids: set[str] = set()

    for raw in raw_mentions:
        if not isinstance(raw, dict):
            continue
        open_msg_id = str(raw.get("openMessageId") or "").strip()
        if not open_msg_id:
            raise AiError("钉钉 @我 消息缺失 openMessageId，已失败关闭停止归档", "mention_scan_incomplete", 502)
        if open_msg_id in existing_msg_ids:
            already_existing_count += 1
            continue
        if open_msg_id in seen_pending_ids:
            continue
        seen_pending_ids.add(open_msg_id)
        pending_mentions.append({
            "openMessageId": open_msg_id[:200],
            "groupName": str(raw.get("groupName") or "").strip()[:200],
            "senderName": str(raw.get("senderName") or "").strip()[:120],
            "sentAt": str(raw.get("sentAt") or "").strip()[:64],
            "text": str(raw.get("text") or "").strip()[:500],
        })

    raw_display = str(getattr(principal, "display_name", "") or "").strip()
    if not raw_display or "@" in raw_display or raw_display.lower() in _GENERIC_OWNER_DISPLAY_NAMES:
        owner_display_name = "邓伟章"
    else:
        owner_display_name = raw_display

    return {
        "businessDate": bdate,
        "scannedCount": int(result.get("scannedCount") or len(raw_mentions)),
        "skippedSingleChat": int(result.get("skippedSingleChat") or 0),
        "skippedOutOfWindow": int(result.get("skippedOutOfWindow") or 0),
        "alreadyExistingCount": already_existing_count,
        "existingTodayMentionCount": existing_today_count,
        "pendingMentions": pending_mentions,
        "existingTitlesSample": titles_sample,
        "ownerDisplayName": owner_display_name,
        "existingMsgIds": sorted(existing_msg_ids)[:200],
        "existingMsgIdsCount": len(existing_msg_ids),
    }


def redact_facts_for_storage(facts: dict[str, Any], exec_result: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a redacted audit summary for `AiDingTalkScheduleRun.facts_json` without raw chat text."""
    pending = facts.get("pendingMentions") if isinstance(facts.get("pendingMentions"), list) else []
    summary: dict[str, Any] = {
        "mode": MENTION_ARCHIVE_MODE,
        "businessDate": str(facts.get("businessDate") or ""),
        "scannedCount": int(facts.get("scannedCount") or 0),
        "skippedSingleChat": int(facts.get("skippedSingleChat") or 0),
        "skippedOutOfWindow": int(facts.get("skippedOutOfWindow") or 0),
        "alreadyExistingCount": int(facts.get("alreadyExistingCount") or 0),
        "existingTodayMentionCount": int(facts.get("existingTodayMentionCount") or 0),
        "pendingCount": len(pending),
        "pendingMessageIds": [str(m.get("openMessageId") or "") for m in pending[:100] if isinstance(m, dict)],
    }
    if isinstance(exec_result, dict):
        summary["execution"] = {
            "createdCount": int(exec_result.get("createdCount") or 0),
            "verifiedCount": int(exec_result.get("verifiedCount") or 0),
            "skippedCount": int(exec_result.get("skippedCount") or 0),
            "mergedCount": int(exec_result.get("mergedCount") or 0),
            "alreadyExistingAdded": int(exec_result.get("alreadyExistingAdded") or 0),
            "failedCount": int(exec_result.get("failedCount") or 0),
            "createdTaskIds": [
                str(c.get("id") or "")
                for c in (exec_result.get("created") or [])
                if isinstance(c, dict) and c.get("id")
            ],
        }
    return summary


def build_llm_facts(facts: dict[str, Any]) -> dict[str, Any]:
    """Trimmed passive dict passed to `chat.answer(..., scheduled_analysis=...)` (<= 140 KB UTF-8)."""
    pending = [dict(m) for m in (facts.get("pendingMentions") or []) if isinstance(m, dict)]
    titles = [str(t) for t in (facts.get("existingTitlesSample") or []) if str(t).strip()]
    payload: dict[str, Any] = {
        "businessDate": str(facts.get("businessDate") or ""),
        "ownerDisplayName": str(facts.get("ownerDisplayName") or "邓伟章"),
        "pendingMentions": pending,
        "existingTitlesSample": titles[:60],
    }
    if len(canonical(payload).encode("utf-8")) <= MAX_LLM_FACTS_UTF8_BYTES:
        return payload

    # Progressive convergence to guarantee UTF-8 size <= 140_000 (well under policy.passive 200KB cap)
    shrink_steps = (
        (240, 120, 60, 30, 80),
        (160, 80, 40, 15, 60),
        (100, 60, 30, 0, 0),
        (60, 40, 20, 0, 0),
    )
    for text_cap, group_cap, sender_cap, title_count, title_len in shrink_steps:
        payload["pendingMentions"] = [
            {
                **m,
                "groupName": str(m.get("groupName") or "")[:group_cap],
                "senderName": str(m.get("senderName") or "")[:sender_cap],
                "text": str(m.get("text") or "")[:text_cap],
            }
            for m in payload["pendingMentions"]
        ]
        payload["existingTitlesSample"] = [t[:title_len] for t in titles[:title_count]] if title_count > 0 else []
        if len(canonical(payload).encode("utf-8")) <= MAX_LLM_FACTS_UTF8_BYTES:
            return payload

    while len(canonical(payload).encode("utf-8")) > MAX_LLM_FACTS_UTF8_BYTES and payload["pendingMentions"]:
        cur_n = len(payload["pendingMentions"])
        drop_n = max(1, cur_n // 5) if cur_n > 10 else 1
        payload["pendingMentions"] = payload["pendingMentions"][: cur_n - drop_n]

    return payload


def _parse_decisions_json(model_reply: str) -> list[dict[str, Any]]:
    raw = str(model_reply or "").strip()
    if not raw:
        raise AiError("模型未返回 @我 归档决策 JSON", "mention_archive_parse_failed", 502)

    m_fence = _CODE_FENCE_RE.match(raw)
    if m_fence:
        raw = m_fence.group(1).strip()
    elif "```" in raw:
        fenced_match = re.search(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", raw, re.DOTALL | re.IGNORECASE)
        if fenced_match:
            raw = fenced_match.group(1).strip()

    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except ValueError:
        first_brace = raw.find("{")
        if first_brace >= 0:
            try:
                parsed, _ = json.JSONDecoder().raw_decode(raw[first_brace:])
            except ValueError as err:
                raise AiError("模型返回的 @我 归档决策不是合法 JSON 对象", "mention_archive_parse_failed", 502) from err
        else:
            raise AiError("模型返回的 @我 归档决策不是合法 JSON 对象", "mention_archive_parse_failed", 502)

    if not isinstance(parsed, dict) or not isinstance(parsed.get("decisions"), list):
        raise AiError("模型返回的 @我 归档决策缺少 decisions 数组", "mention_archive_parse_failed", 502)
    return parsed["decisions"]


def _build_workflow_task_payload(
    decision: dict[str, Any],
    remaining_ids: list[str],
    pending_map: dict[str, dict[str, Any]],
    default_owner: str,
) -> dict[str, str]:
    first_mention = pending_map[remaining_ids[0]]
    groups = list(dict.fromkeys(
        (pending_map[mid].get("groupName") or "钉钉群聊")
        for mid in remaining_ids
        if mid in pending_map
    ))
    group_label = "、".join(groups)[:120] or "钉钉群聊"
    sent_at_label = str(first_mention.get("sentAt") or "-")[:40]
    suffix_head = f"（来源群：{group_label}｜{sent_at_label}｜[钉钉来源ID:"
    suffix_tail = "]）"
    min_body_reserve = 80
    max_ids_chars = max(20, 2000 - len(suffix_head) - len(suffix_tail) - min_body_reserve)
    ids_label = ",".join(remaining_ids)
    if len(ids_label) > max_ids_chars:
        kept_ids: list[str] = []
        used_len = 0
        for mid in remaining_ids:
            add_len = len(mid) + (1 if kept_ids else 0)
            if used_len + add_len > max_ids_chars:
                break
            kept_ids.append(mid)
            used_len += add_len
        if kept_ids:
            ids_label = ",".join(kept_ids)
        else:
            ids_label = remaining_ids[0][:max_ids_chars]
    source_suffix = f"{suffix_head}{ids_label}{suffix_tail}"

    raw_title = str(decision.get("title") or "").strip()
    if not raw_title:
        fallback_txt = str(first_mention.get("text") or "").strip()
        raw_title = fallback_txt[:60] or f"钉钉群 @我 待办（{group_label[:20]}）"
    title = raw_title[:160]

    raw_content = str(decision.get("workContent") or "").strip()
    if not raw_content:
        raw_content = title
    max_body_chars = max(0, 2000 - len(source_suffix))
    if len(raw_content) > max_body_chars:
        if max_body_chars >= 2:
            raw_content = raw_content[: max_body_chars - 1].rstrip() + "…"
        else:
            raw_content = raw_content[:max_body_chars]
    work_content = f"{raw_content}{source_suffix}"
    if len(work_content) > 2000:
        work_content = work_content[:2000]

    category = (str(decision.get("category") or "").strip() or "工作计划")[:80]
    owner = (str(decision.get("owner") or "").strip() or default_owner or "邓伟章")[:120]
    shop_name = (str(decision.get("shopName") or "").strip() or "未关联店铺")[:160]

    start_date = _normalize_calendar_field(decision.get("startDate"))
    due = _normalize_calendar_field(decision.get("due"))
    if start_date != "待排期" and due != "待排期" and due < start_date:
        due = "待排期"

    priority = str(decision.get("priority") or "normal").strip().lower()
    if priority not in _VALID_PRIORITIES:
        priority = "normal"

    # Strictly 8 fields matching backend/workflow/operations.py:create_task
    return {
        "title": title,
        "workContent": work_content,
        "category": category,
        "owner": owner,
        "shopName": shop_name,
        "startDate": start_date,
        "due": due,
        "priority": priority,
    }


def _verify_created_task(
    principal,
    *,
    task_id: str,
    expected_payload: dict[str, str],
    expected_msg_ids: list[str],
) -> dict[str, Any]:
    verify_res = system_actions._signed_request_json(
        "GET",
        system_actions._workflow_reader_base(),
        "/api/workflow/tasks",
        principal,
        query=urlencode({"id": task_id}),
        error_code="workflow_task_verify_failed",
        service_label="运营事务回查服务",
    )
    item = verify_res.get("item") if isinstance(verify_res.get("item"), dict) else None
    if not item:
        raise AiError(f"回查运营事务 {task_id} 未返回有效记录", "workflow_task_verify_failed", 502)
    if str(item.get("id") or "") != task_id:
        raise AiError(f"回查运营事务 ID 不一致：{item.get('id')}", "workflow_task_verify_failed", 502)
    if str(item.get("title") or "") != expected_payload["title"]:
        raise AiError("回查运营事务标题与写入不一致", "workflow_task_verify_failed", 502)
    if str(item.get("owner") or "") != expected_payload["owner"]:
        raise AiError("回查运营事务负责人与写入不一致", "workflow_task_verify_failed", 502)
    if str(item.get("status") or "") != "待开始":
        raise AiError(f"回查运营事务初始状态异常：{item.get('status')}", "workflow_task_verify_failed", 502)
    saved_ids = _extract_source_ids_from_content(str(item.get("workContent") or ""))
    embedded_expected = _extract_source_ids_from_content(expected_payload["workContent"])
    required_ids = [mid for mid in expected_msg_ids if mid in embedded_expected] if embedded_expected else list(expected_msg_ids)
    if not required_ids and embedded_expected:
        required_ids = sorted(embedded_expected)
    missing_ids = [mid for mid in required_ids if mid not in saved_ids]
    if missing_ids:
        raise AiError(f"回查运营事务缺少来源消息ID：{','.join(missing_ids)}", "workflow_task_verify_failed", 502)
    return item


def execute_archive_decisions(
    facts: dict[str, Any],
    model_reply: str,
    principal,
    *,
    request_id: str,
) -> dict[str, Any]:
    """Validate LLM JSON decisions, run secondary idempotency & 30-item cap, create & verify workflow tasks."""
    work_trace_bridge.require_human_l1_admin(principal)
    business_date = str(facts.get("businessDate") or "")
    default_owner = str(facts.get("ownerDisplayName") or "邓伟章")
    pending_list = facts.get("pendingMentions") if isinstance(facts.get("pendingMentions"), list) else []
    pending_map: dict[str, dict[str, Any]] = {
        str(m["openMessageId"]): m
        for m in pending_list
        if isinstance(m, dict) and str(m.get("openMessageId") or "").strip()
    }

    decisions = _parse_decisions_json(model_reply)

    create_candidates: list[tuple[dict[str, Any], list[str]]] = []
    consumed_ids: set[str] = set()
    skipped_count = 0
    merged_count = 0

    for idx, dec in enumerate(decisions, 1):
        if not isinstance(dec, dict):
            raise AiError(f"第 {idx} 条决策格式无效（必须为对象）", "mention_archive_parse_failed", 502)
        action = str(dec.get("action") or "").strip().lower()
        if action not in ("create", "skip"):
            raise AiError(f"第 {idx} 条决策 action 无效：{action}", "mention_archive_parse_failed", 502)

        raw_ids = dec.get("sourceMessageIds")
        if raw_ids is None:
            raw_ids = []
        if not isinstance(raw_ids, list) or not all(isinstance(x, str) for x in raw_ids):
            raise AiError(f"第 {idx} 条决策 sourceMessageIds 必须为字符串数组", "mention_archive_parse_failed", 502)
        dedup_ids = list(dict.fromkeys(x.strip() for x in raw_ids if x.strip()))

        if action == "skip":
            valid_skip_ids = [mid for mid in dedup_ids if mid in pending_map and mid not in consumed_ids]
            consumed_ids.update(valid_skip_ids)
            skipped_count += len(valid_skip_ids) if valid_skip_ids else 1
            continue

        # action == "create": strictly require valid pending openMessageIds (anti-hallucination)
        if not dedup_ids:
            raise AiError(f"第 {idx} 条创建决策缺少 sourceMessageIds", "mention_archive_parse_failed", 502)
        unknown_ids = [mid for mid in dedup_ids if mid not in pending_map]
        if unknown_ids:
            raise AiError(
                f"第 {idx} 条创建决策包含不存在于待归档清单的消息 ID：{unknown_ids[0]}",
                "mention_archive_parse_failed",
                502,
            )
        fresh_ids = [mid for mid in dedup_ids if mid not in consumed_ids]
        if not fresh_ids:
            continue
        consumed_ids.update(fresh_ids)
        if len(fresh_ids) > 1:
            merged_count += len(fresh_ids) - 1
        create_candidates.append((dec, fresh_ids))

    # Secondary idempotency refresh right before writes
    latest_tasks = _fetch_existing_workflow_tasks(principal)
    latest_msg_ids, latest_titles_norm, latest_today_count, _ = _index_existing_tasks(latest_tasks, business_date)

    to_create: list[tuple[dict[str, str], list[str]]] = []
    batch_titles_norm: set[str] = set()
    already_existing_added = 0

    for dec, msg_ids in create_candidates:
        remaining_ids = [mid for mid in msg_ids if mid not in latest_msg_ids]
        if not remaining_ids:
            already_existing_added += 1
            continue
        payload = _build_workflow_task_payload(dec, remaining_ids, pending_map, default_owner)
        norm_title = payload["title"].strip().lower()
        if norm_title in latest_titles_norm or norm_title in batch_titles_norm:
            already_existing_added += 1
            continue
        batch_titles_norm.add(norm_title)
        to_create.append((payload, remaining_ids))

    # Hard 30-task daily cap (never silently truncate; protects both single run & multi-run)
    if to_create:
        projected_today = latest_today_count + len(to_create)
        if len(to_create) > MAX_DAILY_CREATED_TASKS or projected_today > MAX_DAILY_CREATED_TASKS:
            raise AiError(
                f"当日可执行 @我 事项共 {projected_today} 条（已归档 {latest_today_count} 条 + 本次待新建 {len(to_create)} 条），"
                f"超过单日自动归档上限 {MAX_DAILY_CREATED_TASKS} 条，已停止自动写入请人工处理",
                "mention_archive_limit_exceeded",
                409,
            )

    created: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    base_req_id = str(request_id or "mention-archive")[:80]

    for idx, (payload, remaining_ids) in enumerate(to_create, 1):
        task_id = ""
        try:
            write_res = system_actions.execute_workflow_operation_action(
                {"subAction": "create_work_plan", "data": payload},
                principal,
                request_id=f"{base_req_id}:mention-{idx}",
            )
            task_id = str(write_res.get("taskId") or (write_res.get("item") or {}).get("id") or "").strip()
            if not task_id:
                raise AiError("运营事务写入未返回有效 taskId", "workflow_task_create_failed", 502)
            _verify_created_task(
                principal,
                task_id=task_id,
                expected_payload=payload,
                expected_msg_ids=remaining_ids,
            )
            created.append({
                "id": task_id,
                "title": payload["title"],
                "owner": payload["owner"],
                "shopName": payload["shopName"],
                "due": payload["due"],
                "priority": payload["priority"],
                "sourceMessageIds": remaining_ids,
                "verified": True,
            })
        except Exception as err:
            failed.append({
                "title": payload["title"],
                "sourceMessageIds": remaining_ids,
                "taskId": task_id,
                "error": (str(err).strip() or type(err).__name__)[:200],
            })

    return {
        "businessDate": business_date,
        "created": created,
        "createdCount": len(created),
        "verifiedCount": len(created),
        "skippedCount": skipped_count,
        "mergedCount": merged_count,
        "alreadyExistingAdded": already_existing_added,
        "failed": failed,
        "failedCount": len(failed),
    }


def render_archive_report(
    facts: dict[str, Any],
    exec_result: dict[str, Any],
    *,
    for_dingtalk: bool = False,
) -> str:
    """Render redacted summary report for AI Chat or DingTalk (no raw chat text / phone / userId)."""
    bdate = str(facts.get("businessDate") or exec_result.get("businessDate") or "-")
    scanned = int(facts.get("scannedCount") or 0)
    skip_dm = int(facts.get("skippedSingleChat") or 0)
    skip_win = int(facts.get("skippedOutOfWindow") or 0)
    existing_total = int(facts.get("alreadyExistingCount") or 0) + int(exec_result.get("alreadyExistingAdded") or 0)
    created_list = exec_result.get("created") if isinstance(exec_result.get("created"), list) else []
    failed_list = exec_result.get("failed") if isinstance(exec_result.get("failed"), list) else []
    created_cnt = int(exec_result.get("createdCount") or len(created_list))
    verified_cnt = int(exec_result.get("verifiedCount") or created_cnt)
    skipped_cnt = int(exec_result.get("skippedCount") or 0)
    merged_cnt = int(exec_result.get("mergedCount") or 0)
    failed_cnt = int(exec_result.get("failedCount") or len(failed_list))

    priority_label = {"high": "高", "normal": "中", "low": "低"}

    if for_dingtalk:
        lines = [
            f"【钉钉 @我 事项自动归档 · {bdate}】",
            (
                f"扫描 {scanned} 条（跳过单聊 {skip_dm} / 窗口外 {skip_win}）｜"
                f"新建 {created_cnt}（核验通过 {verified_cnt}）｜合并 {merged_cnt}｜"
                f"跳过 {skipped_cnt}｜已存在 {existing_total}｜失败 {failed_cnt}"
            ),
        ]
    else:
        lines = [
            f"# 钉钉 @我 事项自动归档汇总（{bdate}）",
            "",
            f"- **扫描日期**：{bdate}（Asia/Shanghai）",
            f"- **扫描统计**：总扫描 {scanned} 条（过滤单聊 {skip_dm} 条、过滤时间窗外 {skip_win} 条）",
            (
                f"- **归档统计**：新建 **{created_cnt}** 条（回查核验通过 **{verified_cnt}** 条）｜"
                f"合并 {merged_cnt} 条｜跳过非执行项 {skipped_cnt} 条｜已存在跳过 {existing_total} 条｜失败 {failed_cnt} 条"
            ),
        ]

    if created_list:
        lines.append("")
        lines.append("### 新建运营事务清单" if not for_dingtalk else "新建运营事务清单：")
        for idx, item in enumerate(created_list, 1):
            if not isinstance(item, dict):
                continue
            prio = priority_label.get(str(item.get("priority") or "normal"), "中")
            shop = str(item.get("shopName") or "")
            shop_part = f"｜店铺：{shop}" if shop and shop != "未关联店铺" else ""
            lines.append(
                f"{idx}、{item.get('title') or ''}（负责人：{item.get('owner') or '-'}｜截止：{item.get('due') or '待排期'}"
                f"｜优先级：{prio}{shop_part}｜ID：{item.get('id') or '-'}）"
            )
    elif not failed_list:
        lines.append("")
        lines.append("当日无新增需归档的群聊 @我 可执行事项。")

    if failed_list:
        lines.append("")
        lines.append("### ⚠️ 写入或回查失败清单" if not for_dingtalk else "⚠️ 写入或回查失败清单：")
        for idx, fail in enumerate(failed_list, 1):
            if not isinstance(fail, dict):
                continue
            lines.append(f"{idx}、{fail.get('title') or '未命名事项'}：{fail.get('error') or '未知错误'}")

    rendered = "\n".join(lines).strip()
    if for_dingtalk:
        return dingtalk.plain_reply(dingtalk.defuse(rendered), truncate=True)
    return rendered
