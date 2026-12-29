"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";
import { ACTION_CONFIRM_TIMEOUT_MS, confirmFailureText, confirmPartialText } from "@/lib/ai/draft-confirm";
import type { AiProjectScopeSummary } from "@/lib/ai/model-generation";
import { AiDraftSummary } from "./ai-draft-summary";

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

const STATUS_LABELS: Record<ActionDraft["status"], string> = {
  draft: "待人工确认",
  confirmed: "已确认",
  executed: "已执行",
  rejected: "已驳回",
  failed: "执行失败",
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

export default function AiProjectsPanel({
  section = "all",
  onPendingDraftCountChange,
  onStartProjectChat,
}: {
  section?: "all" | "projects" | "drafts";
  onPendingDraftCountChange?: (count: number) => void;
  onStartProjectChat?: (scope: AiProjectScopeSummary) => void;
} = {}) {
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [selected, setSelected] = useState<ProjectItem | null>(null);
  const [creatingProject, setCreatingProject] = useState(false);
  const [drafts, setDrafts] = useState<ActionDraft[]>([]);
  const [draftFilter, setDraftFilter] = useState<"pending" | "done" | "all">("pending");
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
      const nextDrafts = draftRes.items || [];
      setProjects(projRes.items || []);
      setDrafts(nextDrafts);
      setBridge(draftRes.bridgeStatus || null);
      onPendingDraftCountChange?.(nextDrafts.filter((item) => item.status === "draft").length);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [onPendingDraftCountChange]);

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
      setCreatingProject(false);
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
        timeoutMs: ACTION_CONFIRM_TIMEOUT_MS,
        maxBytes: 4 * 1024 * 1024,
      });
      status = result.response.status;
      data = result.data;
    } catch {
      /* Timed out or disconnected after sending: the action may still be running. */
    }
    try {
      await loadAll();
    } finally {
      const succeeded = status !== null && status >= 200 && status < 300;
      const partial = succeeded ? confirmPartialText(data) : "";
      if (succeeded && !partial) setNotice(`已确认并生成审计回执：「${draft.title}」。`);
      else setError(`「${draft.title}」：${partial || confirmFailureText(status, data, (draft as { confirmCode?: string }).confirmCode)}`);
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

  const pendingDrafts = drafts.filter((d) => d.status === "draft");
  const filteredDrafts = draftFilter === "pending"
    ? pendingDrafts
    : draftFilter === "done"
      ? drafts.filter((d) => d.status !== "draft")
      : drafts;

  const showProjects = section === "all" || section === "projects";
  const showDrafts = section === "all" || section === "drafts";

  return (
    <div style={{ display: "grid", gap: 16, marginBottom: 16 }}>
      {error && <div role="alert" className="report-error" style={{ whiteSpace: "pre-wrap" }}>{error}</div>}
      {notice && <div role="status" className="report-note">{notice}</div>}

      {showProjects && (
        <section className="panel ai-admin-card" aria-label="专题项目空间">
          <div className="section-header">
            <div>
              <span className="eyebrow">PROJECT SPACES</span>
              <h3>专题项目空间（{projects.length} 个专项）</h3>
              <p className="report-muted">
                把长期专项（如「大促备战」「季度新品规划」）的参考文件、置顶口径备忘与多个 Chat / Agent 子线程统一归档。
              </p>
            </div>
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <button type="button" className="secondary-button" onClick={() => void loadAll()} disabled={busy}>
                刷新
              </button>
              <button
                type="button"
                className={creatingProject ? "secondary-button" : "primary-button"}
                onClick={() => setCreatingProject((v) => !v)}
                disabled={busy}
              >
                {creatingProject ? "收起新建" : "＋ 新建专题项目"}
              </button>
            </div>
          </div>

          {creatingProject && (
            <div className="panel ai-inline-drawer" style={{ padding: 16, marginBottom: 14, background: "var(--color-bg-subtle)" }}>
              <h4 style={{ marginTop: 0 }}>新建专题项目</h4>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 }}>
                <input placeholder="项目名称（如：双11志高大促作战室）" value={name} onChange={(e) => setName(e.target.value)} />
                <input placeholder="项目目标简述" value={description} onChange={(e) => setDescription(e.target.value)} />
                <textarea style={{ gridColumn: "1 / -1" }} rows={3} placeholder="项目专属指令（自动注入所有关联 Chat 对话）" value={instructions} onChange={(e) => setInstructions(e.target.value)} />
              </div>
              <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                <button type="button" className="primary-button" disabled={busy || !name.trim()} onClick={() => void createProject()}>
                  创建项目空间
                </button>
                <button type="button" className="secondary-button" onClick={() => setCreatingProject(false)}>
                  取消
                </button>
              </div>
            </div>
          )}

          {projects.length === 0 ? (
            <div className="empty-state" style={{ marginTop: 12 }}>
              <strong>暂无专题项目</strong>
              <p>点击右上角「＋ 新建专题项目」即可建立共享资料与专属指令空间。</p>
            </div>
          ) : (
            <div className="report-grid" style={{ marginTop: 12 }}>
              {projects.map((p) => (
                <article key={p.id} className="panel report-card" style={{ borderColor: selected?.id === p.id ? "var(--color-brand)" : undefined }}>
                  <div className="report-card-top">
                    <span className="report-badge">{p.status === "active" ? "进行中" : "已归档"}</span>
                    <span>{p.fileCount} 份资料 · {p.noteCount} 条备忘 · {p.threadCount} 个线程</span>
                  </div>
                  <h4>{p.name}</h4>
                  <p className="report-muted">{p.description || "未填写目标简述"}</p>
                  <div className="report-actions">
                    <button
                      type="button"
                      className={selected?.id === p.id ? "primary-button" : "secondary-button"}
                      onClick={() => (selected?.id === p.id ? setSelected(null) : void openProject(p.id))}
                      disabled={busy}
                    >
                      {selected?.id === p.id ? "当前已展开" : "打开项目工作台"}
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}

          {selected && (
            <div className="panel" style={{ marginTop: 14, padding: 18, borderColor: "var(--color-brand-border)" }}>
              <div className="section-header">
                <div>
                  <h4>当前专项：{selected.name}</h4>
                  <p className="report-muted">{selected.description || "无描述"}</p>
                </div>
                <div className="report-actions">
                  {onStartProjectChat && (
                    <button
                      type="button"
                      className="primary-button"
                      disabled={busy}
                      onClick={() => {
                        const fileNames = (selected.files ?? []).map((f) => f.fileName);
                        const trimmedInstructions = (selected.instructions || "").trim();
                        onStartProjectChat({
                          projectId: selected.id,
                          projectName: selected.name,
                          hasInstructions: trimmedInstructions.length > 0,
                          instructionsChars: trimmedInstructions.length,
                          fileCount: selected.files?.length ?? selected.fileCount ?? 0,
                          fileNames,
                          noteCount: selected.notes?.length ?? selected.noteCount ?? 0,
                        });
                      }}
                    >
                      在项目内开启对话
                    </button>
                  )}
                  <label className="report-import">
                    ＋ 上传项目资料（PDF/DOCX/XLSX/MD）
                    <input type="file" accept=".pdf,.docx,.xlsx,.csv,.md,.txt,.json" disabled={busy} onChange={(e) => { void uploadProjectFile(e.target.files?.[0]); e.target.value = ""; }} />
                  </label>
                  <button type="button" className="secondary-button" onClick={() => setSelected(null)}>收起详情</button>
                </div>
              </div>
              <section className="ai-project-scope-card" aria-label="对话将自动引用的项目范围">
                <div className="ai-project-scope-card-head">
                  <strong>对话将自动引用的项目范围</strong>
                  <span>仅绑定本项目的常规对话生效；开启「临时对话」时不会读取</span>
                </div>
                <div className="ai-project-scope-card-grid">
                  <div>
                    <small>自定义指令</small>
                    <strong>{(selected.instructions || "").trim() ? `已配置 ${(selected.instructions || "").trim().length} 字` : "未配置"}</strong>
                  </div>
                  <div>
                    <small>参考资料</small>
                    <strong>{selected.files?.length ?? selected.fileCount ?? 0} 份文件</strong>
                  </div>
                  <div>
                    <small>项目笔记</small>
                    <strong>{selected.notes?.length ?? selected.noteCount ?? 0} 条笔记</strong>
                  </div>
                </div>
                {(selected.files ?? []).length > 0 && (
                  <p className="ai-project-scope-card-files">
                    文件清单：{(selected.files ?? []).map((f) => f.fileName).join("、")}
                  </p>
                )}
              </section>
              {selected.instructions && (
                <p className="report-note">
                  <strong>专属指令：</strong>{selected.instructions}
                </p>
              )}
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 14, marginTop: 10 }}>
                <div>
                  <h5>项目资料（{selected.files?.length ?? 0}）</h5>
                  {(selected.files ?? []).length === 0 ? (
                    <p className="report-muted">尚未上传参考资料。</p>
                  ) : (
                    <ul>
                      {(selected.files ?? []).map((f) => (
                        <li key={f.id}>
                          <strong>{f.fileName}</strong>（{f.fileKind} · {(f.sizeBytes / 1024).toFixed(1)} KB）
                          <div className="report-muted" style={{ fontSize: 12 }}>{f.parsedSummary}</div>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                <div>
                  <h5>置顶备忘与子线程汇总</h5>
                  <div style={{ display: "flex", gap: 6, marginBottom: 8 }}>
                    <input placeholder="备忘标题" value={noteTitle} onChange={(e) => setNoteTitle(e.target.value)} />
                    <input placeholder="核心口径/决策结论" value={noteContent} onChange={(e) => setNoteContent(e.target.value)} />
                    <button type="button" className="secondary-button" disabled={busy || !noteTitle.trim()} onClick={() => void addNote()}>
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
      )}

      {showDrafts && (
        <section className="panel ai-admin-card" aria-label="受控业务动作与 DWS 确认卡">
          <div className="section-header">
            <div>
              <span className="eyebrow">ACTION DRAFTS &amp; DWS BRIDGE</span>
              <h3>待确认业务执行卡（钉钉 DWS / 推广建议 / 受控写动作）</h3>
              <p className="report-muted">
                所有外部写入均先生成摘要绑定草稿，经人工核对确认后执行并落审计回执。
              </p>
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <span className="report-badge">
                本机 DWS 桥：{bridge?.configured ? "已就绪" : "待本机启动"}
              </span>
              <button type="button" className="secondary-button" onClick={() => void loadAll()} disabled={busy}>
                刷新草稿
              </button>
            </div>
          </div>

          <div className="ai-subview-pills" style={{ marginTop: 10 }}>
            <button type="button" className={draftFilter === "pending" ? "active" : ""} onClick={() => setDraftFilter("pending")}>
              待确认 ({pendingDrafts.length})
            </button>
            <button type="button" className={draftFilter === "done" ? "active" : ""} onClick={() => setDraftFilter("done")}>
              已处理 ({drafts.length - pendingDrafts.length})
            </button>
            <button type="button" className={draftFilter === "all" ? "active" : ""} onClick={() => setDraftFilter("all")}>
              全部记录 ({drafts.length})
            </button>
          </div>

          {filteredDrafts.length === 0 ? (
            <p className="report-muted" style={{ marginTop: 12 }}>
              {draftFilter === "pending"
                ? "当前没有待人工确认的业务动作草稿。在 AI 对话或智能体中发起钉钉日程/待办/文档写入或推广调整草稿后，将集中在此确认。"
                : "暂无对应状态的动作草稿记录。"}
            </p>
          ) : (
            <div className="report-grid" style={{ marginTop: 12 }}>
              {filteredDrafts.map((d) => (
                <article key={d.id} className="panel report-card">
                  <div className="report-card-top">
                    <span className="report-badge">{KIND_LABELS[d.actionKind] || d.actionKind}</span>
                    <span>风险：{d.riskLevel} · {STATUS_LABELS[d.status] || d.status}</span>
                  </div>
                  <h4>{d.title}</h4>
                  <div><AiDraftSummary text={d.summary || "待人工核对具体调整项后确认。"} /></div>
                  <p className="report-muted" style={{ fontSize: 12 }}>
                    摘要绑定：<code>{d.payloadDigest.slice(0, 14)}</code>
                  </p>
                  {d.errorMessage && <p className="report-error">{d.errorMessage}</p>}
                  {d.status === "draft" && (
                    <div className="report-actions">
                      <button type="button" className="primary-button" disabled={busy} onClick={() => void confirmDraft(d)}>
                        确认执行
                      </button>
                      <button type="button" className="secondary-button" disabled={busy} onClick={() => void rejectDraft(d)}>
                        驳回
                      </button>
                    </div>
                  )}
                </article>
              ))}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
