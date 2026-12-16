"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";

type SkillPackageFile = {
  id: string;
  relativePath: string;
  fileRole: string;
  mimeType: string;
  sizeBytes: number;
  sha256: string;
  contentText: string | null;
};

type SkillPackageItem = {
  id: string;
  slug: string;
  name: string;
  description: string;
  version: number;
  sourceKind: "zip_import" | "local_sync" | "distilled" | string;
  sourcePath: string;
  enabled: boolean;
  contentSha256: string;
  fileCount: number;
  scriptCount: number;
  createdBy: string;
  createdAt: string;
  updatedAt: string;
  files?: SkillPackageFile[];
};

type ZipPreview = {
  slug: string;
  name: string;
  description: string;
  totalBytes: number;
  fileCount: number;
  contentSha256: string;
  conflict: boolean;
  existingVersion: number | null;
  files: { relativePath: string; fileRole: string; sizeBytes: number }[];
};

const SOURCE_LABELS: Record<string, string> = {
  local_sync: "本地仓库同步",
  zip_import: "ZIP 包导入",
  distilled: "提炼 2.0 发布",
};

const ROLE_LABELS: Record<string, string> = {
  instructions: "规范正文",
  script: "脚本",
  reference: "参考文档",
  asset: "资产",
};

async function pkgApi<T>(url: string, init: RequestInit = {}): Promise<T> {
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
        : "技能包请求失败",
    );
  }
  return data as T;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || "");
      const idx = result.indexOf(",");
      resolve(idx >= 0 ? result.slice(idx + 1) : result);
    };
    reader.onerror = () => reject(new Error("读取 ZIP 文件失败"));
    reader.readAsDataURL(file);
  });
}

export default function AiSkillPackagesPanel() {
  const [items, setItems] = useState<SkillPackageItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [detail, setDetail] = useState<SkillPackageItem | null>(null);
  const [preview, setPreview] = useState<ZipPreview | null>(null);
  const [pendingZipB64, setPendingZipB64] = useState("");
  const [overwrite, setOverwrite] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await pkgApi<{ items: SkillPackageItem[] }>("/api/ai/skill-packages");
      setItems(res.items || []);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSyncLocal = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await pkgApi<{ found: number; created: number; updated: number; unchanged: number }>(
        "/api/ai/skill-packages",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "sync_local" }),
        },
      );
      setNotice(
        `已同步本地 .agents/skills：发现 ${res.found} 个，新增 ${res.created}，更新 ${res.updated}，无变更 ${res.unchanged}。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSelectZip = async (file?: File) => {
    if (!file) return;
    setBusy(true);
    setError("");
    setNotice("");
    setPreview(null);
    try {
      if (!file.name.toLowerCase().endsWith(".zip")) {
        throw new Error("仅支持上传 .zip 技能包文件。");
      }
      if (file.size > 4 * 1024 * 1024) {
        throw new Error("ZIP 技能包不能超过 4 MB。");
      }
      const b64 = await fileToBase64(file);
      const res = await pkgApi<ZipPreview>("/api/ai/skill-packages", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "preview_zip", base64: b64 }),
      });
      setPendingZipB64(b64);
      setPreview(res);
      setOverwrite(res.conflict);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleCommitZip = async () => {
    if (!pendingZipB64) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await pkgApi<{ outcome: string; item: SkillPackageItem }>(
        "/api/ai/skill-packages",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "import_zip", base64: pendingZipB64, overwrite }),
        },
      );
      setNotice(`已导入技能包「${res.item.name}」（v${res.item.version}，共 ${res.item.fileCount} 个文件）。`);
      setPreview(null);
      setPendingZipB64("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleToggle = async (item: SkillPackageItem) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await pkgApi("/api/ai/skill-packages", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action: "toggle", id: item.id, enabled: !item.enabled }),
      });
      setNotice(item.enabled ? `已停用技能包「${item.name}」` : `已启用技能包「${item.name}」`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleInspect = async (item: SkillPackageItem) => {
    setBusy(true);
    setError("");
    try {
      const res = await pkgApi<{ item: SkillPackageItem }>(
        `/api/ai/skill-packages?id=${encodeURIComponent(item.id)}`,
      );
      setDetail(res.item);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleExportZip = async (item: SkillPackageItem) => {
    setBusy(true);
    setError("");
    try {
      const res = await pkgApi<{ fileName: string; base64: string }>(
        `/api/ai/skill-packages?id=${encodeURIComponent(item.id)}&export=zip`,
      );
      const bin = atob(res.base64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const url = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = res.fileName;
      a.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (item: SkillPackageItem) => {
    if (!window.confirm(`确认删除技能包「${item.name}」（${item.slug}）？`)) return;
    setBusy(true);
    setError("");
    try {
      await pkgApi(`/api/ai/skill-packages?id=${encodeURIComponent(item.id)}`, { method: "DELETE" });
      if (detail?.id === item.id) setDetail(null);
      setNotice(`已删除技能包「${item.name}」。`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel" aria-label="完整形态技能包管理">
      <div className="section-header">
        <div>
          <span className="eyebrow">SKILL PACKAGES · PHASE 3</span>
          <h3>完整形态技能包（SKILL.md + scripts + references）</h3>
          <p className="report-muted">
            支持一键同步仓库 `.agents/skills/`、导入/导出 `.zip` 技能包，并把提炼 2.0 产出的脚本随包挂载。
          </p>
        </div>
        <div className="report-actions">
          <button className="secondary-button" onClick={() => void load()} disabled={loading || busy}>
            刷新技能包
          </button>
          <button className="primary-button" onClick={() => void handleSyncLocal()} disabled={busy}>
            同步本地 .agents/skills
          </button>
          <label className="report-import">
            导入 .zip 技能包
            <input
              type="file"
              accept=".zip"
              disabled={busy}
              onChange={(e) => {
                void handleSelectZip(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </label>
        </div>
      </div>

      {error && (
        <div role="alert" className="report-error">
          {error}
        </div>
      )}
      {notice && (
        <div role="status" className="report-note">
          {notice}
        </div>
      )}

      {preview && (
        <div className="panel" style={{ marginTop: 12 }}>
          <div className="section-header">
            <h4>
              ZIP 导入预检：{preview.name}（{preview.slug}）
            </h4>
            <button onClick={() => { setPreview(null); setPendingZipB64(""); }}>取消</button>
          </div>
          <p>{preview.description || "无描述"}</p>
          <p className="report-muted">
            包含 {preview.fileCount} 个文件 · 共 {(preview.totalBytes / 1024).toFixed(1)} KB · SHA-256{" "}
            <code>{preview.contentSha256.slice(0, 12)}</code>
          </p>
          {preview.conflict && (
            <label className="report-checkbox">
              <input
                type="checkbox"
                checked={overwrite}
                onChange={(e) => setOverwrite(e.target.checked)}
              />
              已存在同名技能包（当前 v{preview.existingVersion}），勾选以覆盖升级新版本
            </label>
          )}
          <ul>
            {preview.files.map((f) => (
              <li key={f.relativePath}>
                <code>{f.relativePath}</code> · {ROLE_LABELS[f.fileRole] || f.fileRole} · {f.sizeBytes} B
              </li>
            ))}
          </ul>
          <div className="report-actions">
            <button
              className="primary-button"
              disabled={busy || (preview.conflict && !overwrite)}
              onClick={() => void handleCommitZip()}
            >
              确认写入技能包
            </button>
          </div>
        </div>
      )}

      {loading && items.length === 0 ? (
        <p className="report-muted">正在加载技能包…</p>
      ) : items.length === 0 ? (
        <p className="report-muted">
          尚未导入完整形态技能包。点击右上角「同步本地 .agents/skills」即可把本地 16 套业务技能一键同步进系统。
        </p>
      ) : (
        <div className="report-grid" style={{ marginTop: 12 }}>
          {items.map((item) => (
            <article key={item.id} className="panel report-card">
              <div className="report-card-top">
                <span className="report-badge">{SOURCE_LABELS[item.sourceKind] || item.sourceKind}</span>
                <span>
                  v{item.version} · {item.enabled ? "已启用" : "已停用"}
                </span>
              </div>
              <h4>{item.name}</h4>
              <p>{item.description || item.slug}</p>
              <p className="report-muted">
                <code>{item.slug}</code> · {item.fileCount} 个文件（含 {item.scriptCount} 个脚本）
              </p>
              <div className="report-actions">
                <button className="secondary-button" disabled={busy} onClick={() => void handleInspect(item)}>
                  查看文件
                </button>
                <button className="secondary-button" disabled={busy} onClick={() => void handleToggle(item)}>
                  {item.enabled ? "停用" : "启用"}
                </button>
                <button className="secondary-button" disabled={busy} onClick={() => void handleExportZip(item)}>
                  导出 .zip
                </button>
                <button className="secondary-button" disabled={busy} onClick={() => void handleDelete(item)}>
                  删除
                </button>
              </div>
            </article>
          ))}
        </div>
      )}

      {detail && (
        <div className="panel" style={{ marginTop: 12 }}>
          <div className="section-header">
            <h4>
              包内容：{detail.name}（<code>{detail.slug}</code> · v{detail.version}）
            </h4>
            <button onClick={() => setDetail(null)}>关闭</button>
          </div>
          {detail.files?.map((f) => (
            <details key={f.id} style={{ marginBottom: 8 }}>
              <summary>
                <code>{f.relativePath}</code> · {ROLE_LABELS[f.fileRole] || f.fileRole} · {f.sizeBytes} B
              </summary>
              {f.contentText ? (
                <pre style={{ maxHeight: 320, overflow: "auto", whiteSpace: "pre-wrap" }}>{f.contentText}</pre>
              ) : (
                <p className="report-muted">二进制资产文件（SHA-256: {f.sha256.slice(0, 16)}）</p>
              )}
            </details>
          ))}
        </div>
      )}
    </section>
  );
}
