"use client";

import { useCallback, useEffect, useState } from "react";

type AccessEventRow = {
  id: number;
  userEmail: string;
  displayName: string;
  staffIdMasked: string;
  eventType: string;
  reason: string;
  page: string;
  storeKeys: string[];
  ip: string;
  occurredAt: string;
};

const EVENT_LABELS: Record<string, string> = {
  login_ok: "登录成功",
  login_failed: "登录失败",
  logout: "退出登录",
  denied: "被拒绝",
  page_view: "打开页面",
  session_revoked: "踢下线/会话撤销",
};

export default function AccessEventsPane({ storeName }: { storeName: (key: string) => string }) {
  const [items, setItems] = useState<AccessEventRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [eventType, setEventType] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const qs = new URLSearchParams({ page: "1", pageSize: "50" });
      if (eventType) qs.set("eventType", eventType);
      const resp = await fetch(`/api/access-control/access-events?${qs.toString()}`, { cache: "no-store" });
      const data = await resp.json().catch(() => null) as { items?: AccessEventRow[]; error?: string } | null;
      if (!resp.ok) throw new Error(data?.error ?? "读取访问记录失败");
      setItems(Array.isArray(data?.items) ? data.items : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "读取访问记录失败");
    } finally {
      setLoading(false);
    }
  }, [eventType]);

  useEffect(() => { void load(); }, [load]);

  return <section className="panel">
    <div className="section-header">
      <div><h2>最近登录和访问</h2><p>记录保留 180 天，不存查询内容；工号仅显示末 4 位。</p></div>
      <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
        <select aria-label="筛选事件类型" value={eventType} onChange={(e) => setEventType(e.target.value)}>
          <option value="">全部事件</option>
          {Object.entries(EVENT_LABELS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <button type="button" className="secondary-button" onClick={() => void load()}>刷新</button>
      </div>
    </div>
    {error && <p className="hint" role="alert">{error}</p>}
    <table className="perm-table">
      <thead><tr><th>时间</th><th>姓名 / 账号</th><th>工号</th><th>店铺</th><th>动作 / 页面</th><th>结果 / 原因</th><th>IP</th></tr></thead>
      <tbody>
        {loading ? <tr><td colSpan={7}>加载中…</td></tr>
          : items.length === 0 ? <tr><td colSpan={7}>暂无记录</td></tr>
            : items.map((row) => <tr key={row.id}>
              <td>{new Date(row.occurredAt).toLocaleString("zh-CN")}</td>
              <td>{row.displayName || row.userEmail || "—"}</td>
              <td>{row.staffIdMasked || "—"}</td>
              <td>{row.storeKeys.length ? row.storeKeys.map(storeName).join("、") : "—"}</td>
              <td>{EVENT_LABELS[row.eventType] ?? row.eventType}{row.page ? `（${row.page}）` : ""}</td>
              <td>{row.reason || (row.eventType === "login_ok" ? "成功" : "—")}</td>
              <td>{row.ip || "—"}</td>
            </tr>)}
      </tbody>
    </table>
  </section>;
}
