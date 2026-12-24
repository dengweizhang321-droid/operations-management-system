"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { requestJson, type JsonValue } from "@/lib/http/api-client";
import { AI_BROWSER_ENDPOINT, fetchBrowserStatus, type AiBrowserStatus } from "./ai-browser-control";

export function browserCardStatusText(status: AiBrowserStatus | null) {
  if (!status) return "正在加载…";
  if (!status.reachable) return "状态：浏览器服务没有运行，暂时无法启用或登录。";
  if (!status.enabled) return "状态：已停用。";
  return status.busy ? "状态：已启用，AI 正在使用。" : "状态：已启用，空闲。";
}

export default function AiBrowserSettingsView() {
  const [status, setStatus] = useState<AiBrowserStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const controllerRef = useRef<AbortController | null>(null);
  // A focus event (e.g. after the confirm dialog) must not abort a change in flight.
  const changingRef = useRef(false);

  /** One request chain at a time; a newer one aborts the older, whose result is then ignored. */
  const run = useCallback(async (work: (signal: AbortSignal) => Promise<string>) => {
    controllerRef.current?.abort();
    const controller = controllerRef.current = new AbortController();
    const { signal } = controller;
    setBusy(true); setError(""); setNotice("");
    let message = "";
    let failure = "";
    try {
      message = await work(signal);
    } catch (reason) {
      failure = reason instanceof Error ? reason.message : "操作失败";
    }
    if (signal.aborted) return;
    try {
      const next = await fetchBrowserStatus(signal);
      if (signal.aborted) return;
      setStatus(next);
    } catch (reason) {
      if (signal.aborted) return;
      setStatus({ configured: false, reachable: false, enabled: false, running: false, busy: false });
      failure ||= reason instanceof Error ? reason.message : "读取 AI 浏览器状态失败";
    }
    setNotice(message); setError(failure); setBusy(false);
  }, []);
  const refresh = useCallback(() => run(async () => ""), [run]);
  useEffect(() => {
    void refresh();
    const focus = () => { if (!changingRef.current) void refresh(); };
    window.addEventListener("focus", focus);
    return () => { window.removeEventListener("focus", focus); controllerRef.current?.abort(); };
  }, [refresh]);

  const send = async (method: "PATCH" | "POST", body: Record<string, JsonValue>, signal: AbortSignal) => {
    await requestJson(AI_BROWSER_ENDPOINT, { method, body, signal });
  };
  const change = (work: (signal: AbortSignal) => Promise<string>) => {
    changingRef.current = true;
    void run(work).finally(() => { changingRef.current = false; });
  };
  const toggle = () => {
    const enabled = !status?.enabled;
    change(async signal => {
      // Ask with the current state, not the one shown when the page was loaded.
      if (!enabled && (await fetchBrowserStatus(signal)).busy
        && !window.confirm("AI 正在使用浏览器。停用会关闭它打开的页面，确定停用吗？")) return "";
      await send("PATCH", { enabled }, signal);
      return enabled ? "已启用。" : "已停用。";
    });
  };
  const show = () => {
    change(async signal => {
      await send("POST", { action: "show" }, signal);
      return "已打开 AI 浏览器，请在里面自己登录网站。";
    });
  };

  return <section className="panel ai-admin-card ai-browser-settings" aria-label="AI 浏览器设置" aria-busy={busy}>
    <div className="section-header">
      <div><h3>AI 浏览器</h3><p>启用后，智能体需要时会自己打开网页。可以搜索、翻页；提交、发送、删除等会先请你确认；不付款、不填密码。</p></div>
      <button type="button" className="secondary-button" onClick={() => void refresh()} disabled={busy}>刷新状态</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <p>{browserCardStatusText(status)}</p>
    <div className="ai-browser-actions">
      <button type="button" className="secondary-button" onClick={toggle} disabled={busy || !status?.reachable}>{status?.enabled ? "停用" : "启用"}</button>
      <button type="button" className="secondary-button" onClick={show} disabled={busy || !status?.reachable || !status.enabled}>打开 AI 浏览器登录网站</button>
    </div>
    <div className="ai-browser-scope">
      <h4>这一版可以做</h4>
      <ul>
        <li>打开网页、阅读内容、上下滚动、返回、刷新、截图。</li>
        <li>直接做：点普通链接、切换页签、翻页和展开、在搜索框里搜索。</li>
        <li>先请你确认：填写、选择、勾选，点提交、发送、删除等按钮。在对话页的确认卡上点“确认执行”后才做。</li>
      </ul>
      <h4>这一版做不到或不允许</h4>
      <ul>
        <li>不付款、充值、提现、转账，不做投放和出价。</li>
        <li>不填密码、验证码和银行卡号，不登录、不改密码、不绑定或注销账号。</li>
        <li>不能上传和下载文件、不能拖动；网页弹出的确认框一律自动取消。</li>
        <li>不打开店铺后台、推广后台、吉客云、支付和网银。</li>
        <li>看不到你日常用的 Chrome，也看不到取数用的浏览器。</li>
        <li>遇到登录或验证，AI 停下来等你处理。</li>
        <li>“全程自动授权”的对话默认不用浏览器，需要时在对话里手动打开。</li>
      </ul>
    </div>
  </section>;
}
