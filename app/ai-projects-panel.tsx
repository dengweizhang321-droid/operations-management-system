"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";

type ProjectFile = {
  id: string;
  fileName: string;
  fileKind: string;
  sizeBytes: number;
  parsedSummary: string;
  createdAt: string;
};

type ProjectNote = {
  id: string;
  title: string;
  content: string;
  pinned: boolean;
  updatedAt: string;
};

type ProjectThread = {
  id: string;
  threadKind: "chat" | "agent";
  threadId: string;
  roleLabel: string;
  statusSummary: string;
  liveTitle: string;
  liveStatus: string;
};

type ProjectItem = {
  id: string;
  name: string;
  description: string;
  instructions: string;
  status: "active" | "archived";
  fileCount: number;
  noteCount: number;
  threadCount: number;
  updatedAt: string;
  files?: ProjectFile[];
  notes?: ProjectNote[];
  threads?: ProjectThread[];
};

type ActionDraft = {
  id: string;
  actionKind: string;
  title: string;
  summary: string;
  payload: Record<string, unknown>;
  payloadDigest: string;
  riskLevel: "low" | "medium" | "high";
  status: "draft" | "confirmed" | "executed" | "rejected" | "failed";
  receipt: Record<string, unknown>;
  errorMessage: string;
  createdAt: string;
};

type BridgeStatus = {
  configured: boolean;
  loopbackValid: boolean;
  readonlyCommands: string[];
  writeConfirmCommands: string[];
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
  jd_promotion_adjustment_draft: "京准通推广调整建议草稿",
  replenishment_draft: "备货建议草稿",
};

async function jsonApi<T>(url: string, init: RequestInit = {}): Promise<T> {
  const { response, data } = await fetchBoundedJson({
    url,
    init: { cache: "no-store", ...init },
    timeoutMs: 30_000,
    maxBytes: 4 * 1024 * 1024,
  });
  if (!response.ok) {
    throw new Error(
      data && typeof data === "object" && "error" in data
        ? String((data as { error?: unknown }).error)
        : "请求失败",
    );
  }
  return data as T;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || "");
      const idx = s.indexOf(",");
      resolve(idx >= 0 ? s.slice(idx + 1) : s);
    };
    reader.onerror = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

export default function AiProjectsPanel() {
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [selected, setSelected] = useState<ProjectItem | null>(null);
  const [drafts, setDrafts] = useState<ActionDraft[]>([]);
  const [bridge, setBridge] = useState<BridgeStatus | null>(null);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [instructions, setInstructions] = useState("");
  const [noteTitle, setNoteTitle] = useState("");
  const [noteContent, setNoteContent] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadAll = useCallback(async () => {
    try {
      const [projRes, draftRes] = await Promise.all([
        jsonApi<{ items: ProjectItem[] }>("/api/ai/projects"),
        jsonApi<{ items: ActionDraft[]; bridgeStatus: BridgeStatus }>("/api/ai/action-drafts"),
      ]);
      setProjects(projRes.items || []);
      setDrafts(draftRes.items || []);
      setBridge(draftRes.bridgeStatus || null);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const openProject = async (id: string) => {
    setBusy(true);
    try {
      const res = await jsonApi<{ item: ProjectItem }>(`/api/ai/projects?id=${encodeURIComponent(id)}`);
      setSelected(res.item);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const createProject = async () => {
    if (!name.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await jsonApi<{ item: ProjectItem }>("/api/ai/projects", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "create", name: name.trim(), description: description.trim(), instructions: instructions.trim() }),
      });
      setName("");
      setDescription("");
      setInstructions("");
      setSelected(res.item);
      setNotice(`已创建专题项目「${res.item.name}」。`);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const uploadProjectFile = async (file?: File) => {
    if (!file || !selected) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const b64 = await fileToBase64(file);
      await jsonApi("/api/ai/projects", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          action: "upload_file",
          projectId: selected.id,
          fileName: file.name,
          mimeType: file.type || "application/octet-stream",
          base64: b64,
        }),
      });
      setNotice(`已解析并存入项目资料「${file.name}」。`);
      await openProject(selected.id);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const addNote = async () => {
    if (!selected || !noteTitle.trim()) return;
    setBusy(true);
    setError("");
    try {
      await jsonApi("/api/ai/projects", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          action: "add_note",
          projectId: selected.id,
          title: noteTitle.trim(),
          content: noteContent.trim(),
          pinned: true,
        }),
      });
      setNoteTitle("");
      setNoteContent("");
      setNotice("已添加置顶项目备忘（将自动注入关联 Chat 对话上下文）。");
      await openProject(selected.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const confirmDraft = async (draft: ActionDraft) => {
    if (!window.confirm(`确认执行草稿「${draft.title}」？摘要：${draft.payloadDigest.slice(0, 12)}`)) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await jsonApi("/api/ai/action-drafts", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "confirm", id: draft.id, expectedDigest: draft.payloadDigest }),
      });
      setNotice(`已确认并生成审计回执：「${draft.title}」。`);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const rejectDraft = async (draft: ActionDraft) => {
    setBusy(true);
    setError("");
    try {
      await jsonApi("/api/ai/action-drafts", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "reject", id: draft.id, reason: "人工驳回" }),
      });
      setNotice(`已驳回草稿：「${draft.title}」。`);
      await loadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "grid", gap: 16, marginBottom: 16 }}>
      <section className="panel" aria-label="专题项目空间">
        <div className="section-header">
          <div>
            <span className="eyebrow">PROJECT SPACES · PHASE 4</span>
            <h3>专题项目空间（共享资料 + 专属指令 + 多线程汇总）</h3>
            <p className="report-muted">
              把大型长期专项（如「双11大促备战」「Q4 净水器新品规划」）的参考文件、置顶备忘、多个 Chat / Agent 子线程统一归档。
            </p>
          </div>
          <button className="secondary-button" onClick={() => void loadAll()} disabled={busy}>
            刷新项目与草稿
          </button>
        </div>

        {error && <div role="alert" className="report-error">{error}</div>}
        {notice && <div role="status" className="report-note">{notice}</div>}

        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginTop: 12 }}>
          <div className="panel">
            <h4>新建专题项目</h4>
            <div style={{ display: "grid", gap: 8 }}>
              <input placeholder="项目名称（如：双11志高大促作战室）" value={name} onChange={(e) => setName(e.target.value)} />
              <input placeholder="项目目标简述" value={description} onChange={(e) => setDescription(e.target.value)} />
              <textarea rows={3} placeholder="项目专属指令（自动注入所有关联 Chat 对话）" value={instructions} onChange={(e) => setInstructions(e.target.value)} />
              <button className="primary-button" disabled={busy || !name.trim()} onClick={() => void createProject()}>
                创建项目空间
              </button>
            </div>
          </div>

          <div className="panel">
            <h4>我的项目列表（{projects.length}）</h4>
            {projects.length === 0 ? (
              <p className="report-muted">暂无专题项目，可在左侧快速创建。</p>
            ) : (
              <div style={{ display: "grid", gap: 8 }}>
                {projects.map((p) => (
                  <div key={p.id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", borderBottom: "1px solid var(--border, #e5e7eb)", paddingBottom: 6 }}>
                    <div>
                      <strong>{p.name}</strong>
                      <div className="report-muted" style={{ fontSize: 12 }}>
                        {p.fileCount} 份资料 · {p.noteCount} 条备忘 · {p.threadCount} 个线程
                      </div>
                    </div>
                    <button className="secondary-button" onClick={() => void openProject(p.id)} disabled={busy}>
                      打开
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>

        {selected && (
          <div className="panel" style={{ marginTop: 12 }}>
            <div className="section-header">
              <div>
                <h4>{selected.name}</h4>
                <p className="report-muted">{selected.description || "无描述"}</p>
              </div>
              <div className="report-actions">
                <label className="report-import">
                  上传项目资料（PDF/DOCX/XLSX/MD）
                  <input type="file" accept=".pdf,.docx,.xlsx,.csv,.md,.txt,.json" disabled={busy} onChange={(e) => { void uploadProjectFile(e.target.files?.[0]); e.target.value = ""; }} />
                </label>
                <button onClick={() => setSelected(null)}>收起</button>
              </div>
            </div>
            {selected.instructions && (
              <p className="report-note">
                <strong>专属指令：</strong>{selected.instructions}
              </p>
            )}
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
              <div>
                <h5>项目资料（{selected.files?.length ?? 0}）</h5>
                <ul>
                  {(selected.files ?? []).map((f) => (
                    <li key={f.id}>
                      <strong>{f.fileName}</strong>（{f.fileKind} · {(f.sizeBytes / 1024).toFixed(1)} KB）
                      <div className="report-muted" style={{ fontSize: 12 }}>{f.parsedSummary}</div>
                    </li>
                  ))}
                </ul>
              </div>
              <div>
                <h5>置顶备忘与子线程汇总</h5>
                <div style={{ display: "flex", gap: 6, marginBottom: 8 }}>
                  <input placeholder="备忘标题" value={noteTitle} onChange={(e) => setNoteTitle(e.target.value)} />
                  <input placeholder="核心口径/决策结论" value={noteContent} onChange={(e) => setNoteContent(e.target.value)} />
                  <button className="secondary-button" disabled={busy || !noteTitle.trim()} onClick={() => void addNote()}>
                    添加
                  </button>
                </div>
                <ul>
                  {(selected.notes ?? []).map((n) => (
                    <li key={n.id}>
                      <strong>{n.pinned ? "📌 " : ""}{n.title}</strong>：{n.content}
                    </li>
                  ))}
                </ul>
                {(selected.threads ?? []).length > 0 && (
                  <ul>
                    {(selected.threads ?? []).map((t) => (
                      <li key={t.id}>
                        <code>{t.threadKind}</code> · {t.roleLabel || t.liveTitle || t.threadId}（{t.liveStatus || "已关联"}）
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </div>
        )}
      </section>

      <section className="panel" aria-label="受控业务动作与 DWS 确认卡">
        <div className="section-header">
          <div>
            <span className="eyebrow">DWS LOOPBACK BRIDGE &amp; ACTION DRAFTS</span>
            <h3>业务执行确认卡（钉钉 DWS / 京准通推广建议草稿）</h3>
            <p className="report-muted">
              所有外部写入（钉钉建待办/文档、京准通调价调预算清单）均强制先生成摘要绑定草稿，经人工点击确认后再执行并落审计回执。
            </p>
          </div>
          <span className="report-badge">
            宿主机 127.0.0.1 DWS 桥：{bridge?.configured ? "已就绪" : "待本机启动"}
          </span>
        </div>

        {drafts.length === 0 ? (
          <p className="report-muted" style={{ marginTop: 8 }}>
            暂无待确认的业务动作草稿。Chat 或 Agent 生成钉钉待办/京准通推广调整建议草稿后将集中呈现在此确认。
          </p>
        ) : (
          <div className="report-grid" style={{ marginTop: 12 }}>
            {drafts.map((d) => (
              <article key={d.id} className="panel report-card">
                <div className="report-card-top">
                  <span className="report-badge">{KIND_LABELS[d.actionKind] || d.actionKind}</span>
                  <span>风险：{d.riskLevel} · 状态：{d.status}</span>
                </div>
                <h4>{d.title}</h4>
                <p>{d.summary || "待人工核对具体调整项后确认。"}</p>
                <p className="report-muted" style={{ fontSize: 12 }}>
                  摘要绑定：<code>{d.payloadDigest.slice(0, 14)}</code>
                </p>
                {d.errorMessage && <p className="report-error">{d.errorMessage}</p>}
                {d.status === "draft" && (
                  <div className="report-actions">
                    <button className="primary-button" disabled={busy} onClick={() => void confirmDraft(d)}>
                      确认执行
                    </button>
                    <button className="secondary-button" disabled={busy} onClick={() => void rejectDraft(d)}>
                      驳回
                    </button>
                  </div>
                )}
              </article>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
