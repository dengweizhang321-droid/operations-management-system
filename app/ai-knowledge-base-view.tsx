"use client";

import { useCallback, useEffect, useState } from "react";
import { fetchBoundedJson } from "@/lib/ai/bounded-fetch";

type KbDoc = {
  id: string;
  title: string;
  docKind: "structured_table" | "manual_doc" | "after_sales_qa" | "policy_doc";
  fileName: string;
  category: string;
  brand: string;
  version: string;
  status: "active" | "archived";
  chunkCount: number;
  indexedChunkCount: number;
  updatedAt: string;
};

type KbSearchHit = {
  id: string;
  documentTitle: string;
  version: string;
  chunkKind: string;
  headingPath: string;
  productCode: string;
  skuId: string;
  brand: string;
  category: string;
  citation: string;
  content: string;
  rrfScore: number;
  lexicalScore?: number;
  vectorScore?: number;
  rerankScore?: number;
  exactCodeHit?: boolean;
};

type ModelBadge = { id: string; name: string; modelName: string } | null;

const DOC_KIND_LABELS: Record<string, string> = {
  structured_table: "结构化参数表（1行1卡）",
  manual_doc: "产品说明书/手册",
  after_sales_qa: "售后问答库",
  policy_doc: "运营/质保规范",
};

async function kbApi<T>(url: string, init: RequestInit = {}): Promise<T> {
  const { response, data } = await fetchBoundedJson({
    url,
    init: { cache: "no-store", ...init },
    timeoutMs: 45_000,
    maxBytes: 6 * 1024 * 1024,
  });
  if (!response.ok) {
    throw new Error(
      data && typeof data === "object" && "error" in data
        ? String((data as { error?: unknown }).error)
        : "产品知识库请求失败",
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

export default function AiKnowledgeBaseView() {
  const [docs, setDocs] = useState<KbDoc[]>([]);
  const [embeddingModel, setEmbeddingModel] = useState<ModelBadge>(null);
  const [rerankModel, setRerankModel] = useState<ModelBadge>(null);
  const [title, setTitle] = useState("");
  const [docKind, setDocKind] = useState<KbDoc["docKind"]>("structured_table");
  const [category, setCategory] = useState("");
  const [brand, setBrand] = useState("");
  const [version, setVersion] = useState("1.0");
  const [textContent, setTextContent] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<KbSearchHit[]>([]);
  const [searchMeta, setSearchMeta] = useState<{ matchMode: string; degradedToLexical: boolean; reranked: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [ingestOpen, setIngestOpen] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    try {
      const res = await kbApi<{ items: KbDoc[]; embeddingModel: ModelBadge; rerankModel: ModelBadge }>(
        "/api/ai/knowledge-base",
      );
      setDocs(res.items || []);
      setEmbeddingModel(res.embeddingModel || null);
      setRerankModel(res.rerankModel || null);
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const handleFileUpload = async (file?: File) => {
    if (!file) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const b64 = await fileToBase64(file);
      const res = await kbApi<{ item: KbDoc; indexReport?: { embedded: number; reused: number; degradedToLexical: boolean } }>(
        "/api/ai/knowledge-base",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            action: "ingest",
            title: title.trim() || file.name.replace(/\.[^.]+$/, ""),
            docKind,
            fileName: file.name,
            mimeType: file.type || "application/octet-stream",
            base64: b64,
            category: category.trim(),
            brand: brand.trim(),
            version: version.trim() || "1.0",
            autoIndex: true,
          }),
        },
      );
      setTitle("");
      setNotice(
        `已入库「${res.item.title}」：共 ${res.item.chunkCount} 个知识片段，向量已索引 ${res.item.indexedChunkCount} 个${res.indexReport?.degradedToLexical ? "（未配置 Embedding 模型，当前自动使用精确型号 + BM25 词法召回）" : ""}。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleTextIngest = async () => {
    if (!title.trim() || !textContent.trim()) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await kbApi<{ item: KbDoc }>("/api/ai/knowledge-base", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          action: "ingest",
          title: title.trim(),
          docKind,
          fileName: `${title.trim()}.md`,
          mimeType: "text/markdown",
          textContent: textContent.trim(),
          category: category.trim(),
          brand: brand.trim(),
          version: version.trim() || "1.0",
          autoIndex: true,
        }),
      });
      setTitle("");
      setTextContent("");
      setNotice(`已录入知识文档「${res.item.title}」（${res.item.chunkCount} 个片段）。`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleReindex = async (doc: KbDoc) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await kbApi<{ embedded: number; reused: number; degradedToLexical: boolean }>(
        "/api/ai/knowledge-base",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "reindex", documentId: doc.id, force: false }),
        },
      );
      setNotice(
        res.degradedToLexical
          ? "未配置可用 Embedding 模型（请在「AI 管理」中新增能力类型为“向量 Embedding”的模型）。"
          : `增量索引完成：新计算 ${res.embedded} 条，SHA-256 复用 ${res.reused} 条。`,
      );
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (doc: KbDoc) => {
    if (!window.confirm(`确认删除产品知识文档「${doc.title}」及其全部切块？`)) return;
    setBusy(true);
    setError("");
    try {
      await kbApi(`/api/ai/knowledge-base?id=${encodeURIComponent(doc.id)}`, { method: "DELETE" });
      setNotice(`已删除「${doc.title}」。`);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const handleSearch = async () => {
    if (!query.trim()) return;
    setBusy(true);
    setError("");
    try {
      const res = await kbApi<{ items: KbSearchHit[]; matchMode: string; degradedToLexical: boolean; reranked: boolean }>(
        "/api/ai/knowledge-base",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "search", query: query.trim(), limit: 5 }),
        },
      );
      setHits(res.items || []);
      setSearchMeta({ matchMode: res.matchMode, degradedToLexical: res.degradedToLexical, reranked: res.reranked });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label="产品知识库与混合向量 RAG">
      <div className="section-header">
        <div>
          <span className="eyebrow">PRODUCT KNOWLEDGE RAG</span>
          <h3>产品知识库（已入库 {docs.length} 份 · 双轨切块 + 混合向量 RRF 检索）</h3>
          <p className="report-muted">
            结构化 Excel/CSV 参数表按「1 行 1 完整型号卡片」入库，说明书 PDF/DOCX/MD 按章节树滑窗切块；Chat 问答自动召回并强制标注出处。
          </p>
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
          <span className="report-badge">
            Embedding：{embeddingModel ? `${embeddingModel.name} (${embeddingModel.modelName})` : "未配置（自动词法降级）"}
          </span>
          <span className="report-badge">
            Rerank：{rerankModel ? rerankModel.name : "未启用（RRF 直出）"}
          </span>
          <button type="button" className="secondary-button" onClick={() => void load()} disabled={busy}>
            刷新
          </button>
          <button type="button" className={ingestOpen || docs.length === 0 ? "secondary-button" : "primary-button"} onClick={() => setIngestOpen((v) => !v)} disabled={busy}>
            {ingestOpen ? "收起导入" : "＋ 导入产品资料"}
          </button>
        </div>
      </div>

      {error && <div role="alert" className="report-error">{error}</div>}
      {notice && <div role="status" className="report-note">{notice}</div>}

      {(ingestOpen || docs.length === 0) && (
        <div className="panel" style={{ marginTop: 12, padding: 16, background: "var(--color-bg-subtle)" }}>
          <h4 style={{ marginTop: 0 }}>导入产品资料（参数表 / 说明书 / 售后问答）</h4>
          <div style={{ display: "grid", gap: 8 }}>
            <input placeholder="文档标题（如：2026志高直饮机参数总表）" value={title} onChange={(e) => setTitle(e.target.value)} />
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: 6 }}>
              <select value={docKind} onChange={(e) => setDocKind(e.target.value as KbDoc["docKind"])}>
                {Object.entries(DOC_KIND_LABELS).map(([k, label]) => (
                  <option key={k} value={k}>{label}</option>
                ))}
              </select>
              <input placeholder="品类（如：直饮机）" value={category} onChange={(e) => setCategory(e.target.value)} />
              <input placeholder="品牌（如：志高）" value={brand} onChange={(e) => setBrand(e.target.value)} />
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <input style={{ width: 90 }} placeholder="版本" value={version} onChange={(e) => setVersion(e.target.value)} />
              <label className="report-import">
                上传文件（.xlsx / .csv / .pdf / .docx / .md）
                <input
                  type="file"
                  accept=".xlsx,.csv,.pdf,.docx,.md,.txt"
                  disabled={busy}
                  onChange={(e) => {
                    void handleFileUpload(e.target.files?.[0]);
                    e.target.value = "";
                  }}
                />
              </label>
            </div>
            <textarea
              rows={3}
              placeholder="或直接粘贴产品卖点、售后 FAQ 正文快速录入…"
              value={textContent}
              onChange={(e) => setTextContent(e.target.value)}
            />
            <div>
              <button type="button" className="primary-button" disabled={busy || !title.trim() || !textContent.trim()} onClick={() => void handleTextIngest()}>
                录入粘贴正文
              </button>
            </div>
          </div>
        </div>
      )}

      <div className="panel" style={{ marginTop: 14, padding: 16 }}>
        <h4 style={{ marginTop: 0 }}>混合检索效果实测（Chat 同款召回引擎）</h4>
        <div style={{ display: "flex", gap: 8 }}>
          <input
            style={{ flex: 1 }}
            placeholder="输入型号或问题验证召回，例如：ZG-70L 功率多大？或 商用开水器怎么清洗水垢？"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter") void handleSearch(); }}
          />
          <button type="button" className="primary-button" disabled={busy || !query.trim()} onClick={() => void handleSearch()}>
            测试召回
          </button>
        </div>
        {searchMeta && (
          <p className="report-muted" style={{ fontSize: 12, marginTop: 6 }}>
            模式：<code>{searchMeta.matchMode}</code> · Rerank：{searchMeta.reranked ? "已精排" : "未启用"}
            {searchMeta.degradedToLexical ? " · 已自动降级为精确型号 + BM25 检索" : ""}
          </p>
        )}
        {hits.length > 0 && (
          <div style={{ display: "grid", gap: 8, marginTop: 8, maxHeight: 260, overflow: "auto" }}>
            {hits.map((h) => (
              <div key={h.id} style={{ border: "1px solid var(--border, #e5e7eb)", borderRadius: 6, padding: 8 }}>
                <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12 }}>
                  <strong>{h.citation}</strong>
                  <span>
                    RRF {h.rrfScore.toFixed(4)}
                    {h.exactCodeHit ? " · 精确型号命中" : ""}
                    {typeof h.vectorScore === "number" ? ` · 向量 ${h.vectorScore.toFixed(3)}` : ""}
                  </span>
                </div>
                <pre style={{ margin: "4px 0 0", whiteSpace: "pre-wrap", fontSize: 12 }}>{h.content}</pre>
              </div>
            ))}
          </div>
        )}
      </div>

      <div style={{ marginTop: 14 }}>
        <h4>已入库产品知识文档（{docs.length}）</h4>
        {docs.length === 0 ? (
          <p className="report-muted">尚未导入产品知识文档。上传商品参数 Excel 或说明书后，Chat 将自动启用精确型号+语义混合召回。</p>
        ) : (
          <div className="report-grid" style={{ marginTop: 8 }}>
            {docs.map((doc) => (
              <article key={doc.id} className="panel report-card">
                <div className="report-card-top">
                  <span className="report-badge">{DOC_KIND_LABELS[doc.docKind] || doc.docKind}</span>
                  <span>v{doc.version}</span>
                </div>
                <h4>{doc.title}</h4>
                <p className="report-muted">
                  {doc.brand || "未标品牌"} · {doc.category || "未标品类"} · 共 {doc.chunkCount} 切块（已向量化 {doc.indexedChunkCount}）
                </p>
                <div className="report-actions">
                  <button type="button" className="secondary-button" disabled={busy} onClick={() => void handleReindex(doc)}>
                    增量重算向量
                  </button>
                  <button type="button" className="secondary-button" disabled={busy} onClick={() => void handleDelete(doc)}>
                    删除
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
