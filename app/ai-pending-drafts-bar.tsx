"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";

type PendingDraft = {
  id: string;
  actionKind: string;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  payloadDigest: string;
  riskLevel: string;
  status: string;
  errorMessage: string;
  createdAt: string;
};

const KIND_LABELS: Record<string, string> = {
  dingtalk_calendar_draft: "钉钉日程草稿",
  dingtalk_todo_draft: "钉钉待办草稿",
  dingtalk_doc_draft: "钉钉文档草稿",
  dingtalk_reminder_draft: "钉钉提醒草稿",
  jd_promotion_adjustment_draft: "京准通推广调整建议草稿",
  replenishment_draft: "备货建议草稿",
};

export function AiPendingDraftsBar({ enabled }: { enabled: boolean }) {
  const [drafts, setDrafts] = useState<PendingDraft[]>([]);
  const [busyId, setBusyId] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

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
      const items = (data as { items?: PendingDraft[] }).items;
      if (Array.isArray(items)) setDrafts(items);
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

  const confirmDraft = async (draft: PendingDraft) => {
    setBusyId(draft.id);
    setError("");
    setNotice("");
    try {
      const { response, data } = await fetchBoundedJson({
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
        timeoutMs: 30_000,
        maxBytes: 2 * 1024 * 1024,
      });
      if (!response.ok) {
        const msg =
          data && typeof data === "object" && "error" in data
            ? String((data as { error?: unknown }).error)
            : "确认执行失败";
        throw new Error(msg);
      }
      setNotice(`已确认并写入钉钉：「${draft.title}」`);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      await refresh();
    } finally {
      setBusyId("");
    }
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

  if (!enabled || (drafts.length === 0 && !notice && !error)) return null;

  return (
    <section
      aria-label="待确认钉钉与业务动作"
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
          <strong>! {error}</strong>
          <button type="button" className="text-button" onClick={() => setError("")}>关闭</button>
        </div>
      )}
      {drafts.map((d) => (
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
              <code style={{ fontSize: 11, opacity: 0.7 }}>SHA:{d.payloadDigest.slice(0, 10)}</code>
            </div>
            {d.summary && <div style={{ fontSize: 12, opacity: 0.85, marginTop: 2 }}>{d.summary}</div>}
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
