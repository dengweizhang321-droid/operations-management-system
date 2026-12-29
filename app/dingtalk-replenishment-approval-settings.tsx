"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { requestJson } from "@/lib/http/api-client";

export type ApprovalSettingsConfig = {
  enabled: boolean;
  systemLaunch: boolean;
  version: number;
  updatedAt: string | null;
  updatedBy: string | null;
  source: "default" | "override";
  workflowId: string;
  baseName: string;
  tableName: string;
  canWrite: boolean;
};

type ApprovalSwitchState = Pick<ApprovalSettingsConfig, "enabled" | "systemLaunch">;

const ENDPOINT = "/api/inventory/replenishment/approval-settings";

export function approvalStatusBadge(
  enabled: boolean,
  systemLaunch: boolean,
): { label: string; tone: "success" | "gray" } {
  if (!enabled) {
    return { label: "未开启", tone: "gray" };
  }
  return systemLaunch
    ? { label: "已开启 · 系统代发起", tone: "success" }
    : { label: "已开启 · 人工点发起", tone: "success" };
}

export function nextApprovalSwitchDraft(
  current: ApprovalSwitchState,
  key: "enabled" | "systemLaunch",
  nextValue: boolean,
): ApprovalSwitchState {
  if (key === "enabled") {
    if (!nextValue) {
      return { enabled: false, systemLaunch: false };
    }
    return { enabled: true, systemLaunch: current.enabled ? current.systemLaunch : false };
  }
  if (!current.enabled) {
    return { enabled: false, systemLaunch: false };
  }
  return { enabled: true, systemLaunch: nextValue };
}

export function isApprovalSettingsDirty(
  saved: ApprovalSwitchState | null,
  draft: ApprovalSwitchState | null,
): boolean {
  if (!saved || !draft) return false;
  return saved.enabled !== draft.enabled || saved.systemLaunch !== draft.systemLaunch;
}

function messageOf(reason: unknown, fallback: string) {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

function isAbortError(reason: unknown) {
  return (
    (typeof DOMException !== "undefined" && reason instanceof DOMException && reason.name === "AbortError")
    || (reason instanceof Error && reason.name === "AbortError")
  );
}

function formatDateTime(value: string | null) {
  if (!value) return "—";
  const normalized = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value)
    ? `${value.replace(" ", "T")}Z`
    : value;
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "Asia/Shanghai",
  }).format(date);
}

export default function DingTalkReplenishmentApprovalSettings({ canManage }: { canManage: boolean }) {
  const [saved, setSaved] = useState<ApprovalSettingsConfig | null>(null);
  const [draft, setDraft] = useState<ApprovalSettingsConfig | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const controllerRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);
  const saveControllerRef = useRef<AbortController | null>(null);
  const saveGenerationRef = useRef(0);

  const load = useCallback(async () => {
    if (!canManage) return;
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const payload = await requestJson<{ config: ApprovalSettingsConfig }>(ENDPOINT, {
        signal: controller.signal,
      });
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setSaved(payload.config);
      setDraft(payload.config);
    } catch (reason) {
      if (controller.signal.aborted || generation !== generationRef.current || isAbortError(reason)) return;
      setError(messageOf(reason, "钉钉备货自动提交审批配置读取失败。"));
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (generation === generationRef.current) setLoading(false);
    }
  }, [canManage]);

  useEffect(() => {
    if (!canManage) {
      controllerRef.current?.abort();
      controllerRef.current = null;
      generationRef.current += 1;
      saveControllerRef.current?.abort();
      saveControllerRef.current = null;
      saveGenerationRef.current += 1;
      setSaved(null);
      setDraft(null);
      setLoading(false);
      setSaving(false);
      setError("");
      setNotice("");
      return;
    }
    void load();
    return () => {
      controllerRef.current?.abort();
      controllerRef.current = null;
      generationRef.current += 1;
      saveControllerRef.current?.abort();
      saveControllerRef.current = null;
      saveGenerationRef.current += 1;
    };
  }, [canManage, load]);

  const toggleSwitch = (key: "enabled" | "systemLaunch") => {
    if (!canManage || !draft || !saved?.canWrite || loading || saving) return;
    const next = nextApprovalSwitchDraft(draft, key, !draft[key]);
    setDraft({ ...draft, enabled: next.enabled, systemLaunch: next.systemLaunch });
    setNotice("");
  };

  const save = async () => {
    if (!canManage || !saved || !draft || !saved.canWrite || saving || loading) return;
    if (saveControllerRef.current) return;
    if (!isApprovalSettingsDirty(saved, draft)) return;
    controllerRef.current?.abort();
    controllerRef.current = null;
    generationRef.current += 1;
    setLoading(false);

    const generation = ++saveGenerationRef.current;
    const controller = new AbortController();
    saveControllerRef.current = controller;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const payload = await requestJson<{ config: ApprovalSettingsConfig }>(ENDPOINT, {
        method: "PATCH",
        body: {
          enabled: draft.enabled,
          systemLaunch: draft.systemLaunch,
          expectedVersion: saved.version,
        },
        signal: controller.signal,
      });
      if (controller.signal.aborted || generation !== saveGenerationRef.current) return;
      setSaved(payload.config);
      setDraft(payload.config);
      setNotice(
        payload.config.enabled
          ? payload.config.systemLaunch
            ? "审批开关已保存并实时生效：当前已开启，绑定本人私聊输码时由系统自动代点发起。"
            : "审批开关已保存并实时生效：当前已开启，审批表由对应运营人工点发起。"
          : "审批开关已保存并实时生效：已关闭备货自动提交审批能力。",
      );
    } catch (reason) {
      if (controller.signal.aborted || generation !== saveGenerationRef.current || isAbortError(reason)) return;
      setError(messageOf(reason, "钉钉备货自动提交审批开关保存失败。"));
    } finally {
      if (saveControllerRef.current === controller) saveControllerRef.current = null;
      if (generation === saveGenerationRef.current) setSaving(false);
    }
  };

  if (!canManage) {
    return (
      <section
        className="panel launch-followup-robot dingtalk-settings-form"
        aria-label="钉钉备货自动提交审批设置"
      >
        <header>
          <div>
            <h3>钉钉备货自动提交审批</h3>
            <p>控制「志高助手」钉钉私聊里的“新建备货计划并提交审批”能力；修改实时生效，独立保存于本机运行配置，不会被代码发布覆盖。</p>
          </div>
          <div>
            <span className="status status-gray">仅管理员</span>
          </div>
        </header>
        <section className="inventory-feedback" role="note" style={{ marginTop: 14, marginBottom: 0 }}>
          <span aria-hidden="true">i</span>
          <div>
            <strong>无权查看或修改</strong>
            <p>仅无数据范围限制的管理员可查看和修改钉钉备货自动提交审批开关。</p>
          </div>
        </section>
      </section>
    );
  }

  const busy = loading || saving;
  const dirty = isApprovalSettingsDirty(saved, draft);
  const canEdit = Boolean(saved?.canWrite);
  const badge = draft
    ? approvalStatusBadge(draft.enabled, draft.systemLaunch)
    : loading
      ? { label: "读取中", tone: "gray" as const }
      : { label: "未加载", tone: "gray" as const };
  const lastSavedText = saved
    ? saved.source === "default" && !saved.updatedAt
      ? "当前沿用默认配置（尚未在网页修改）"
      : `上次保存：${formatDateTime(saved.updatedAt)}${saved.updatedBy ? ` · ${saved.updatedBy}` : ""} · v${saved.version}`
    : loading
      ? "正在读取配置…"
      : "尚未读取到配置";

  return (
    <section
      className="panel launch-followup-robot dingtalk-settings-form"
      aria-label="钉钉备货自动提交审批设置"
      aria-busy={busy}
    >
      <header>
        <div>
          <h3>钉钉备货自动提交审批</h3>
          <p>控制「志高助手」钉钉私聊里的“新建备货计划并提交审批”能力；修改实时生效，独立保存于本机运行配置，不会被代码发布覆盖。</p>
        </div>
        <div>
          <span className={`status status-${badge.tone}`}>{badge.label}</span>
        </div>
      </header>

      {(error || notice) && (
        <section
          className={`inventory-feedback ${error ? "inventory-feedback-error" : "inventory-feedback-success"}`}
          role={error ? "alert" : "status"}
          style={{ marginTop: 14, marginBottom: 0 }}
        >
          <span aria-hidden="true">{error ? "!" : "✓"}</span>
          <div>
            <strong>{error ? "处理失败" : "保存成功"}</strong>
            <p>{error || notice}</p>
          </div>
        </section>
      )}

      {saved && draft && !canEdit && (
        <section className="inventory-feedback" role="note" style={{ marginTop: 14, marginBottom: 0 }}>
          <span aria-hidden="true">i</span>
          <div>
            <strong>当前为只读模式</strong>
            <p>仅无数据范围限制的管理员可修改钉钉备货自动提交审批开关。</p>
          </div>
        </section>
      )}

      {saved && draft && (
        <>
          <div style={{ marginTop: 14 }}>
            <div className="toggle-row" style={{ padding: "12px 0" }}>
              <div>
                <strong>启用备货自动提交审批（总开关）</strong>
                <small>开启后可在与志高助手的钉钉私聊中下达备货审批指令；确认 4 位确认码后自动建计划、写《备货计划进销存表》、上传明细附图，审批发起后自动通知备货群。</small>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={draft.enabled}
                aria-label="启用备货自动提交审批（总开关）"
                disabled={busy || !canEdit}
                onClick={() => toggleSwitch("enabled")}
                className={`toggle ${draft.enabled ? "on" : ""}`}
                style={{ flexShrink: 0, cursor: busy || !canEdit ? "not-allowed" : "pointer", opacity: busy || !canEdit ? 0.5 : 1 }}
              >
                <i />
              </button>
            </div>

            <div className="toggle-row" style={{ padding: "12px 0" }}>
              <div>
                <strong>允许系统自动代点「备货流程发起」（systemLaunch）</strong>
                <small>关闭时由对应运营在钉钉备货表手点一次「备货流程发起」；开启后仅当对应运营是绑定账号本人且本人在私聊输码时由系统自动触发，其他运营仍退回手点。</small>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={draft.systemLaunch}
                aria-label="允许系统自动代点「备货流程发起」（systemLaunch）"
                disabled={busy || !canEdit || !draft.enabled}
                onClick={() => toggleSwitch("systemLaunch")}
                className={`toggle ${draft.systemLaunch ? "on" : ""}`}
                style={{ flexShrink: 0, cursor: busy || !canEdit || !draft.enabled ? "not-allowed" : "pointer", opacity: busy || !canEdit || !draft.enabled ? 0.45 : 1 }}
              >
                <i />
              </button>
            </div>
          </div>

          <div className="launch-followup-robot-notice">
            <strong>安全门禁</strong>
            <span>
              目标表：{saved.baseName} / {saved.tableName} · 工作流编号：{saved.workflowId}。
              无论开关处于哪一档，钉钉私聊提交审批均永久强制本人输入 4 位确认码，不受全程自动授权跳过。
            </span>
          </div>
        </>
      )}

      <div className="launch-followup-robot-actions">
        <span>{lastSavedText}</span>
        <button
          type="button"
          className="secondary-button"
          disabled={busy}
          onClick={() => void load()}
        >
          {loading ? "加载中…" : "重新加载"}
        </button>
        <button
          type="button"
          className="primary-button"
          disabled={busy || !saved || !draft || !canEdit || !dirty}
          onClick={() => void save()}
        >
          {saving ? "保存中…" : "保存审批开关"}
        </button>
      </div>
    </section>
  );
}
