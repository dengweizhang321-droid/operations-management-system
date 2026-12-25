"use client";

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";
import { ACTION_CONFIRM_TIMEOUT_MS, confirmFailureText, confirmPartialText } from "@/lib/ai/draft-confirm";
import { AiBrowserActionCard, AiBrowserActionResult, BROWSER_ACTION_KIND, BROWSER_CONTINUE_HINT, BROWSER_CONTINUE_WAITING, browserCardPhase, browserConfirmOutcome, cleanLine, readBrowserAction, type BrowserContinueHandler, type BrowserOutcome } from "./ai-browser-action-card";
import { AiDraftSummary } from "./ai-draft-summary";

type PendingDraft = {
  id: string;
  actionKind: string;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  payloadDigest: string;
  confirmCode?: string;
  sourceChannel?: string;
  expiresAt?: string | null;
  riskLevel: string;
  status: string;
  errorMessage: string;
  createdAt: string;
};

const KIND_LABELS: Record<string, string> = {
  dingtalk_calendar_draft: "钉钉日程草稿",
  dingtalk_calendar_reschedule_draft: "钉钉日程改期",
  dingtalk_calendar_cancel_draft: "取消钉钉日程",
  dingtalk_todo_draft: "钉钉待办草稿",
  dingtalk_todo_complete_draft: "完成钉钉待办",
  dingtalk_doc_draft: "钉钉文档草稿",
  dingtalk_sheet_draft: "钉钉在线表格",
  dingtalk_aitable_upsert_draft: "钉钉 AI 表格写入",
  dingtalk_drive_archive_draft: "钉盘文件归档",
  dingtalk_reminder_draft: "钉钉提醒草稿",
  dingtalk_bot_notify_draft: "志高助手机器人通知",
  dingtalk_oa_approve_draft: "OA 审批同意",
  dingtalk_oa_reject_draft: "OA 审批拒绝",
  dingtalk_mail_draft: "钉钉发送邮件",
  system_autoimport_trigger_draft: "重新排队自动导入",
  system_space_image_draft: "AI 空间生成图片",
  system_knowledge_ingest_draft: "产品知识库入库",
  system_config_update_draft: "系统配置更新",
  inventory_plan_action: "库存备货与监控操作",
  workflow_operation_action: "运营事务与工作计划",
  auxiliary_config_action: "系统辅助配置",
  jd_promotion_adjustment_draft: "京准通推广调整建议草稿",
  replenishment_draft: "备货建议草稿",
  browser_action_draft: "网页操作确认",
};

/** Read outside render: this clock is only consulted in effects and event handlers. */
const serverTime = (offset: number) => Date.now() + offset;

export function AiPendingDraftsBar({ enabled, continueRef }: { enabled: boolean; continueRef?: RefObject<BrowserContinueHandler | null> }) {
  const [drafts, setDrafts] = useState<PendingDraft[]>([]);
  const [busyId, setBusyId] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  // Browser action cards: their results stay after the card leaves the list.
  const [outcomes, setOutcomes] = useState<BrowserOutcome[]>([]);
  const [now, setNow] = useState(() => Date.now());
  const browserLock = useRef(false);
  const attempted = useRef(new Set<string>());
  const [attemptedIds, setAttemptedIds] = useState<string[]>([]);
  // Server clock minus this one, so that the countdown does not depend on the viewer's clock.
  const clockOffset = useRef(0);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    try {
      const { response, data } = await fetchBoundedJson({
        url: "/api/ai/action-drafts?status=draft",
        init: { cache: "no-store" },
        timeoutMs: 10_000,
        maxBytes: 1024 * 1024,
      });
      if (!response.ok || !data || typeof data !== "object") return;
      const serverNow = Date.parse(response.headers.get("date") ?? "");
      if (Number.isFinite(serverNow)) clockOffset.current = Math.abs(serverNow - Date.now()) > 5_000 ? serverNow - Date.now() : 0;
      const items = (data as { items?: PendingDraft[] }).items;
      if (Array.isArray(items)) { setNow(serverTime(clockOffset.current)); setDrafts(items); }
    } catch {
      /* Silent background poll; explicit actions surface errors. */
    }
  }, [enabled]);

  useEffect(() => {
    if (!enabled) return;
    void refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, 5_000);
    const onFocus = () => void refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [enabled, refresh]);

  const hasBrowserDraft = drafts.some(d => d.actionKind === BROWSER_ACTION_KIND);
  useEffect(() => {
    if (!enabled || !hasBrowserDraft) return;
    const tick = () => setNow(serverTime(clockOffset.current));
    tick();
    const timer = window.setInterval(tick, 1_000);
    return () => window.clearInterval(timer);
  }, [enabled, hasBrowserDraft]);

  const report = (outcome: BrowserOutcome) => setOutcomes(items => [...items.filter(item => item.id !== outcome.id), outcome].slice(-5));
  /** One request per card, ever: no retry, whatever came back. */
  const confirmBrowser = async (draft: PendingDraft) => {
    if (browserLock.current || attempted.current.has(draft.id)) return;
    if (browserCardPhase(draft.expiresAt, serverTime(clockOffset.current)) !== "open") return;
    browserLock.current = true;
    attempted.current.add(draft.id);
    setAttemptedIds(ids => [...ids, draft.id]);
    setBusyId(draft.id);
    const title = cleanLine(draft.title) || "网页操作";
    let status: number | null = null;
    let data: unknown = null;
    try {
      const result = await fetchBoundedJson({
        url: "/api/ai/action-drafts",
        init: {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "confirm", id: draft.id, expectedDigest: draft.payloadDigest }),
        },
        timeoutMs: 30_000,
        maxBytes: 2 * 1024 * 1024,
      });
      status = result.response.status;
      data = result.data;
    } catch {
      /* Timed out or disconnected after sending: the outcome is unknown. */
    }
    const outcome = browserConfirmOutcome(status, data, title);
    const card = readBrowserAction(draft.payload);
    report({ id: draft.id, tone: outcome.tone, text: outcome.text });
    browserLock.current = false;
    setBusyId("");
    void refresh();
    if (!outcome.executed) return;
    const waiting = () => report({ id: draft.id, tone: "ok", text: `${outcome.text}${BROWSER_CONTINUE_WAITING}` });
    const continued = await (continueRef?.current?.(card?.sessionId ?? "", card?.operationId ?? "", waiting) ?? Promise.resolve(false)).catch(() => false);
    report({ id: draft.id, tone: "ok", text: `${outcome.text}${continued ? "AI 正在接着核对页面。" : BROWSER_CONTINUE_HINT}` });
  };
  const rejectBrowser = async (draft: PendingDraft) => {
    if (browserLock.current) return;
    browserLock.current = true;
    try {
      await rejectDraft(draft);
    } finally {
      browserLock.current = false;
    }
  };

  const confirmDraft = async (draft: PendingDraft) => {
    setBusyId(draft.id);
    setError("");
    setNotice("");
    let status: number | null = null;
    let data: unknown = null;
    try {
      const result = await fetchBoundedJson({
        url: "/api/ai/action-drafts",
        init: {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            action: "confirm",
            id: draft.id,
            expectedDigest: draft.payloadDigest,
          }),
        },
        timeoutMs: ACTION_CONFIRM_TIMEOUT_MS,
        maxBytes: 2 * 1024 * 1024,
      });
      status = result.response.status;
      data = result.data;
    } catch {
      /* Timed out or disconnected after sending: the action may still be running. */
    }
    const succeeded = status !== null && status >= 200 && status < 300;
    const partial = succeeded ? confirmPartialText(data) : "";
    if (succeeded && !partial) setNotice(`已确认并执行：「${draft.title}」`);
    else setError(`「${draft.title}」：${partial || confirmFailureText(status, data, draft.confirmCode)}`);
    await refresh();
    setBusyId("");
  };

  const rejectDraft = async (draft: PendingDraft) => {
    setBusyId(draft.id);
    setError("");
    try {
      const { response, data } = await fetchBoundedJson({
        url: "/api/ai/action-drafts",
        init: {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            action: "reject",
            id: draft.id,
            reason: "用户在对话页取消",
          }),
        },
        timeoutMs: 15_000,
        maxBytes: 512 * 1024,
      });
      if (!response.ok) {
        const msg =
          data && typeof data === "object" && "error" in data
            ? String((data as { error?: unknown }).error)
            : "驳回失败";
        throw new Error(msg);
      }
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyId("");
    }
  };

  const shown = drafts.filter(d => d.actionKind !== BROWSER_ACTION_KIND
    || busyId === d.id || browserCardPhase(d.expiresAt, now) !== "gone");
  const hasBrowserCard = shown.some(d => d.actionKind === BROWSER_ACTION_KIND);

  if (!enabled || (shown.length === 0 && !notice && !error && outcomes.length === 0)) return null;

  return (
    <section
      aria-label="待确认钉钉与业务动作"
      className={hasBrowserCard || outcomes.length ? "ai-drafts-bar has-browser" : undefined}
      style={{
        margin: "8px 16px 0",
        padding: "10px 14px",
        borderRadius: 10,
        border: "1px solid var(--primary, #2563eb)",
        background: "var(--surface-elevated, #f8fafc)",
        display: "grid",
        gap: 8,
      }}
    >
      {notice && (
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 13, color: "#15803d" }} role="status">
          <strong>✓ {notice}</strong>
          <button type="button" className="text-button" onClick={() => setNotice("")}>关闭</button>
        </div>
      )}
      {error && (
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 13, color: "#b91c1c" }} role="alert">
          <strong style={{ whiteSpace: "pre-wrap" }}>! {error}</strong>
          <button type="button" className="text-button" onClick={() => setError("")}>关闭</button>
        </div>
      )}
      {outcomes.map(outcome => <AiBrowserActionResult key={outcome.id} outcome={outcome}
        onClose={() => setOutcomes(items => items.filter(item => item.id !== outcome.id))} />)}
      {shown.map((d) => d.actionKind === BROWSER_ACTION_KIND ? (
        <AiBrowserActionCard key={d.id} title={d.title} payload={d.payload} expiresAt={d.expiresAt} now={now}
          busy={Boolean(busyId)} busyHere={busyId === d.id} attempted={attemptedIds.includes(d.id)}
          onConfirm={() => void confirmBrowser(d)} onReject={() => void rejectBrowser(d)} />
      ) : (
        <div
          key={d.id}
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 12,
            flexWrap: "wrap",
            paddingTop: 2,
          }}
        >
          <div style={{ flex: 1, minWidth: 240 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <span className="report-badge">{KIND_LABELS[d.actionKind] || d.actionKind}</span>
              <strong style={{ fontSize: 14 }}>{d.title}</strong>
              {d.confirmCode && <code style={{ fontSize: 11, fontWeight: 600, color: "#1d4ed8" }}>确认码:{d.confirmCode}</code>}
              <code style={{ fontSize: 11, opacity: 0.7 }}>SHA:{d.payloadDigest.slice(0, 10)}</code>
            </div>
            {d.summary && <div style={{ fontSize: 12, opacity: 0.85, marginTop: 2 }}><AiDraftSummary text={d.summary} /></div>}
          </div>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <button
              type="button"
              className="primary-button"
              disabled={Boolean(busyId)}
              onClick={() => void confirmDraft(d)}
            >
              {busyId === d.id ? "执行中…" : "确认执行"}
            </button>
            <button
              type="button"
              className="secondary-button"
              disabled={Boolean(busyId)}
              onClick={() => void rejectDraft(d)}
            >
              驳回
            </button>
          </div>
        </div>
      ))}
    </section>
  );
}
