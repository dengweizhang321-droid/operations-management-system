"use client";

import { useEffect, useRef, useState } from "react";
import { scheduleErrorLabel } from "@/lib/ai/schedule-presentation";

export type DingTalkDeliveryAlertCategory = "rejected" | "missed_window" | "failed" | "unknown";

export type DingTalkDeliveryAlert = {
  runId: string;
  scheduleId: string;
  scheduleName: string;
  executionMode: string;
  deliveryChannel: string;
  scheduledAt: string;
  status: string;
  deliveryStatus: string;
  deliveryOutcome: string;
  category: DingTalkDeliveryAlertCategory | string;
  errorCode: string;
  httpStatus?: number | null;
};

export type DingTalkDeliveryAlertCounts = {
  total: number;
  rejected: number;
  missedWindow: number;
  failed: number;
  unknown: number;
};

export type DingTalkDeliveryAlertsPayload = {
  checkedAt?: string;
  date?: string;
  activeAlerts: DingTalkDeliveryAlert[];
  recentFailures?: DingTalkDeliveryAlert[];
  counts?: Partial<DingTalkDeliveryAlertCounts>;
};

const DELIVERY_ALERT_ERROR_OVERRIDES: Record<string, string> = {
  dingtalk_send_rejected: "钉钉明确拒绝本次投递",
  dingtalk_send_unavailable: "钉钉消息请求未发出",
  dingtalk_token_unavailable: "获取钉钉应用令牌失败",
  dingtalk_upload_unavailable: "媒体上传未确认，未发送到收件人",
  dingtalk_identity_unavailable: "发送前无法确认投递身份",
  dingtalk_preparation_interrupted: "投递准备中断，未发出消息请求",
  bot_credentials_unavailable: "读取机器人凭据失败",
};

export function formatDeliveryAlertCategory(category: string): { label: string; tone: "danger" | "warning" } {
  switch (category) {
    case "rejected":
      return { label: "平台拒收", tone: "danger" };
    case "missed_window":
      return { label: "过窗未发", tone: "warning" };
    case "unknown":
      return { label: "结果未知", tone: "warning" };
    case "failed":
    default:
      return { label: "投递失败", tone: "danger" };
  }
}

export function deliveryAlertReasonText(
  alert: Pick<DingTalkDeliveryAlert, "category" | "errorCode" | "httpStatus" | "deliveryOutcome" | "status">,
): string {
  const code = (alert.errorCode || "").trim();
  const base =
    (code && (DELIVERY_ALERT_ERROR_OVERRIDES[code] || scheduleErrorLabel(code)))
    || (alert.category === "rejected"
      ? "钉钉平台拒绝接收本次定时投递"
      : alert.category === "missed_window"
        ? "执行器错过计划时段，未补发"
        : alert.category === "unknown"
          ? "平台受理结果未确认，未自动重发"
          : `投递异常（${alert.deliveryOutcome || alert.status || "failed"}）`);
  return alert.httpStatus ? `${base}（HTTP ${alert.httpStatus}）` : base;
}

function formatBeijingTime(value: string): string {
  if (!value || !Number.isFinite(Date.parse(value))) return value || "—";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(new Date(value));
}

function summarizeCounts(alerts: DingTalkDeliveryAlert[], counts?: Partial<DingTalkDeliveryAlertCounts>) {
  const rejected = typeof counts?.rejected === "number" ? counts.rejected : alerts.filter((a) => a.category === "rejected").length;
  const missedWindow = typeof counts?.missedWindow === "number" ? counts.missedWindow : alerts.filter((a) => a.category === "missed_window").length;
  const failed = typeof counts?.failed === "number" ? counts.failed : alerts.filter((a) => a.category === "failed").length;
  const unknown = typeof counts?.unknown === "number" ? counts.unknown : alerts.filter((a) => a.category === "unknown").length;
  return [
    rejected > 0 ? `被拒 ${rejected}` : "",
    missedWindow > 0 ? `过窗 ${missedWindow}` : "",
    failed > 0 ? `失败 ${failed}` : "",
    unknown > 0 ? `未知 ${unknown}` : "",
  ].filter(Boolean);
}

type Props = {
  currentUser?: { role?: string; scopeRestricted?: boolean } | null;
  refreshNonce?: number;
  compact?: boolean;
  showManageLink?: boolean;
};

export default function DingTalkDeliveryAlertBanner({
  currentUser,
  refreshNonce = 0,
  compact = false,
  showManageLink = false,
}: Props) {
  const canReadAlerts = Boolean(
    currentUser
    && (currentUser.role === "admin" || currentUser.role === "operator")
    && !currentUser.scopeRestricted,
  );
  const [alerts, setAlerts] = useState<DingTalkDeliveryAlert[]>([]);
  const [counts, setCounts] = useState<Partial<DingTalkDeliveryAlertCounts> | undefined>(undefined);
  const [expanded, setExpanded] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);

  useEffect(() => {
    if (!canReadAlerts) {
      generationRef.current += 1;
      controllerRef.current?.abort();
      controllerRef.current = null;
      setAlerts([]);
      setCounts(undefined);
      return;
    }
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;

    void fetch("/api/ai/dingtalk-delivery-alerts", { cache: "no-store", signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) return null;
        return (await response.json().catch(() => null)) as DingTalkDeliveryAlertsPayload | null;
      })
      .then((payload) => {
        if (controller.signal.aborted || generation !== generationRef.current) return;
        if (!payload || !Array.isArray(payload.activeAlerts)) {
          setAlerts([]);
          setCounts(undefined);
          return;
        }
        setAlerts(payload.activeAlerts);
        setCounts(payload.counts);
      })
      .catch(() => {
        if (!controller.signal.aborted && generation === generationRef.current) {
          setAlerts([]);
          setCounts(undefined);
        }
      });

    return () => {
      controller.abort();
      generationRef.current += 1;
    };
  }, [canReadAlerts, refreshNonce]);

  if (!canReadAlerts || alerts.length === 0) return null;

  const summaryParts = summarizeCounts(alerts, counts);
  const hasDanger = alerts.some((item) => formatDeliveryAlertCategory(item.category).tone === "danger");
  const visibleAlerts = expanded ? alerts : alerts.slice(0, 5);
  const hiddenCount = Math.max(0, alerts.length - 5);
  const canManageSchedules = showManageLink && currentUser?.role === "admin" && !currentUser.scopeRestricted;
  const isTruncated = expanded && typeof counts?.total === "number" && counts.total > alerts.length;

  return (
    <section
      className="panel"
      role="alert"
      aria-label="定时钉钉投递异常提醒"
      style={{
        marginBottom: compact ? "10px" : "14px",
        padding: compact ? "10px 14px" : "12px 16px",
        borderRadius: "8px",
        border: `1px solid ${hasDanger ? "#fecdca" : "#fedf89"}`,
        background: hasDanger ? "#fef3f2" : "#fffaeb",
        color: hasDanger ? "#b42318" : "#b54708",
        fontSize: "13px",
        lineHeight: 1.5,
      }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between", gap: "8px" }}>
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "8px" }}>
          <strong>定时钉钉投递异常提醒</strong>
          <span style={{ fontWeight: 600 }}>
            {summaryParts.length > 0 ? summaryParts.join(" / ") : `共 ${alerts.length} 项`}
          </span>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
          {hiddenCount > 0 && (
            <button
              type="button"
              className="text-button"
              onClick={() => setExpanded((prev) => !prev)}
              style={{ color: hasDanger ? "#b42318" : "#b54708", fontSize: "12px", fontWeight: 600 }}
            >
              {expanded ? "收起明细" : `展开全部（+${hiddenCount}）`}
            </button>
          )}
          {canManageSchedules && (
            <a
              href="/?module=ai&view=scheduled"
              style={{ color: hasDanger ? "#b42318" : "#b54708", fontSize: "12px", fontWeight: 600, textDecoration: "underline" }}
            >
              前往钉钉定时推送排查 →
            </a>
          )}
        </div>
      </div>
      <ul style={{ margin: "8px 0 0", paddingLeft: "18px", display: "grid", gap: "5px" }}>
        {visibleAlerts.map((alert) => {
          const badge = formatDeliveryAlertCategory(alert.category);
          const isDangerBadge = badge.tone === "danger";
          return (
            <li key={alert.runId} style={{ color: "#1d2939" }}>
              <span
                style={{
                  display: "inline-block",
                  padding: "1px 6px",
                  marginRight: "6px",
                  borderRadius: "999px",
                  fontSize: "11px",
                  fontWeight: 600,
                  border: `1px solid ${isDangerBadge ? "#fecdca" : "#fedf89"}`,
                  background: isDangerBadge ? "#fee4e2" : "#fef0c7",
                  color: isDangerBadge ? "#b42318" : "#b54708",
                }}
              >
                {badge.label}
              </span>
              <strong>{alert.scheduleName}</strong>
              <span style={{ color: "#475467", marginLeft: "6px", fontVariantNumeric: "tabular-nums" }}>
                {formatBeijingTime(alert.scheduledAt)}
              </span>
              <span style={{ color: "#475467", marginLeft: "6px" }}>
                · {deliveryAlertReasonText(alert)}
              </span>
            </li>
          );
        })}
      </ul>
      {isTruncated && (
        <p style={{ margin: "6px 0 0", fontSize: "12px", color: "#475467" }}>
          已展示最新 {alerts.length} 项（共 {counts?.total} 项异常）
        </p>
      )}
    </section>
  );
}
