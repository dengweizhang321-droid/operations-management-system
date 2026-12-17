"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import Image from "next/image";

type SceneId = "product_main" | "sku_spec" | "product_detail" | "promotion" | "buyer_show_draft";
type ImageSize = "1024x1024" | "1024x1536" | "1536x1024";
type SpaceScene = { id: SceneId; label: string; description: string; defaultSize: ImageSize; draftOnly?: boolean };
type SpaceReferenceImage = {
  id?: string;
  source: "own_sku" | "market_competitor" | "custom";
  imageUrl: string;
  label?: string;
  productName?: string;
  sku?: string;
};
type SpaceTemplate = {
  id: string;
  scene: SceneId;
  name: string;
  size: ImageSize;
  modelProfileId: string | null;
  version: number;
  isEnabled: boolean;
  isDefault: boolean;
};
type SpaceProfile = { id: string; name: string; modelName: string; imageAdmissions?: { scene: SceneId; size: ImageSize }[] };

function admittedProfiles(profiles: SpaceProfile[] | undefined, template: SpaceTemplate | null | undefined) {
  if (!template) return [];
  return (profiles ?? []).filter((profile) => profile.imageAdmissions?.some(
    (admission) => admission.scene === template.scene && admission.size === template.size,
  ));
}

function chooseProfile(profiles: SpaceProfile[], preferredId: string, fallbackId?: string | null) {
  return profiles.find((item) => item.id === preferredId)?.id
    ?? profiles.find((item) => item.id === fallbackId)?.id
    ?? profiles[0]?.id ?? "";
}
type SpaceMeta = {
  scenes: SpaceScene[];
  templates: SpaceTemplate[];
  profiles: SpaceProfile[];
  limits: { maximumImages: number; maximumDailyImagesPerOwner: number; maximumActiveJobsPerOwner: number };
  permissions: { canGenerate: boolean; canManage: boolean };
  safetyNotice: string;
};
type SpaceAsset = {
  id: string;
  jobId: string;
  itemId: string;
  scene: SceneId;
  productName: string;
  brand: string;
  sku: string;
  mimeType: string;
  byteSize: number;
  width: number;
  height: number;
  favorite: boolean;
  generatedByAi: true;
  reviewRequired: true;
  contentUrl: string;
  createdAt: string;
};
type SpaceJobItem = {
  id: string;
  ordinal: number;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  errorCode: string;
  errorMessage: string;
  asset: SpaceAsset | null;
};
type SpaceJob = {
  id: string;
  scene: SceneId;
  templateName: string;
  modelProfileName: string;
  modelName: string;
  productName: string;
  brand: string;
  sku: string;
  size: ImageSize;
  requestedCount: number;
  succeededCount: number;
  failedCount: number;
  cancelledCount: number;
  status: "queued" | "running" | "succeeded" | "partial" | "failed" | "cancelled";
  cancelRequested: boolean;
  errorMessage: string;
  createdAt: string;
  updatedAt: string;
  items: SpaceJobItem[];
};
type Pagination = { page: number; pageSize: number; total: number; returned: number; hasMore: boolean; truncated: boolean };
type SpaceDraft = {
  scene: SceneId;
  templateId: string;
  modelProfileId: string;
  productName: string;
  brand: string;
  sku: string;
  sellingPoints: string;
  additionalInstructions: string;
  referenceImages: SpaceReferenceImage[];
  count: number;
};

const emptyPagination: Pagination = { page: 1, pageSize: 20, total: 0, returned: 0, hasMore: false, truncated: false };

function initialDraft(): SpaceDraft {
  return {
    scene: "product_main",
    templateId: "",
    modelProfileId: "",
    productName: "",
    brand: "",
    sku: "",
    sellingPoints: "",
    additionalInstructions: "",
    referenceImages: [],
    count: 1,
  };
}

async function readJson<T>(response: Response, fallback: string): Promise<T> {
  const payload = await response.json().catch(() => null) as (T & { error?: string }) | null;
  if (!response.ok) throw new Error(payload?.error || fallback);
  if (!payload) throw new Error(fallback);
  return payload;
}

function localDateTime(value: string | null | undefined) {
  if (!value) return "—";
  const normalized = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(value) ? `${value.replace(" ", "T")}Z` : value;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(date);
}

const statusText: Record<SpaceJob["status"], string> = {
  queued: "排队中",
  running: "生成中",
  succeeded: "已完成",
  partial: "部分完成",
  failed: "失败",
  cancelled: "已取消",
};

export default function AiSpaceView({
  onOpenManagement,
}: {
  onOpenManagement: () => void;
}) {
  const [meta, setMeta] = useState<SpaceMeta | null>(null);
  const [jobs, setJobs] = useState<SpaceJob[]>([]);
  const [jobsPagination, setJobsPagination] = useState<Pagination>(emptyPagination);
  const [assets, setAssets] = useState<SpaceAsset[]>([]);
  const [assetsPagination, setAssetsPagination] = useState<Pagination>({ ...emptyPagination, pageSize: 24 });
  const [favoritesOnly, setFavoritesOnly] = useState(false);
  const [draft, setDraft] = useState<SpaceDraft>(() => initialDraft());
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [syncWarning, setSyncWarning] = useState("");
  const [refQuery, setRefQuery] = useState("");
  const [refKind, setRefKind] = useState<"all" | "own_sku" | "market_competitor">("all");
  const [refCandidates, setRefCandidates] = useState<SpaceReferenceImage[]>([]);
  const [refWarnings, setRefWarnings] = useState<string[]>([]);
  const [refLoading, setRefLoading] = useState(false);
  const [creatingTpl, setCreatingTpl] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);
  const assetsPageControllerRef = useRef<AbortController | null>(null);
  const assetsPageGenerationRef = useRef(0);
  const favoritesOnlyRef = useRef(false);
  const jobsRef = useRef<SpaceJob[]>([]);
  const submissionRef = useRef<{ signature: string; clientRequestId: string; acceptedJobId?: string } | null>(null);

  const upsertAcceptedJob = useCallback((job: SpaceJob, replayed: boolean) => {
    const existed = jobsRef.current.some((item) => item.id === job.id);
    const nextJobs = [job, ...jobsRef.current.filter((item) => item.id !== job.id)].slice(0, 20);
    jobsRef.current = nextJobs;
    setJobs(nextJobs);
    setJobsPagination((current) => {
      const total = existed
        ? Math.max(current.total, nextJobs.length)
        : Math.max(nextJobs.length, current.total + (replayed ? 0 : 1));
      return {
        ...current,
        page: 1,
        returned: nextJobs.length,
        total,
        hasMore: total > nextJobs.length,
        truncated: total > nextJobs.length,
      };
    });
  }, []);

  const alignDraftWithMeta = useCallback((nextMeta: SpaceMeta) => {
    setDraft((current) => {
      const sceneTemplates = nextMeta.templates.filter((item) => item.scene === current.scene && item.isEnabled);
      const template = sceneTemplates.find((item) => item.id === current.templateId)
        ?? sceneTemplates.find((item) => item.isDefault)
        ?? sceneTemplates[0];
      const profileId = chooseProfile(admittedProfiles(nextMeta.profiles, template), current.modelProfileId, template?.modelProfileId);
      return { ...current, templateId: template?.id ?? "", modelProfileId: profileId };
    });
  }, []);

  const loadWorkspace = useCallback(async (options: { quiet?: boolean; favorites?: boolean } = {}) => {
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    assetsPageControllerRef.current?.abort();
    assetsPageGenerationRef.current += 1;
    const controller = new AbortController();
    controllerRef.current = controller;
    if (options.quiet) setRefreshing(true);
    else setLoading(true);
    setError("");
    const favorites = options.favorites ?? favoritesOnly;
    try {
      const [metaResponse, jobsResponse, assetsResponse] = await Promise.all([
        fetch("/api/ai/space/meta", { cache: "no-store", signal: controller.signal }),
        fetch("/api/ai/space/jobs?page=1&pageSize=20", { cache: "no-store", signal: controller.signal }),
        fetch(`/api/ai/space/assets?page=1&pageSize=24${favorites ? "&favorites=1" : ""}`, { cache: "no-store", signal: controller.signal }),
      ]);
      const [nextMeta, nextJobs, nextAssets] = await Promise.all([
        readJson<SpaceMeta>(metaResponse, "读取 AI 空间配置失败"),
        readJson<{ items: SpaceJob[]; pagination: Pagination }>(jobsResponse, "读取生成任务失败"),
        readJson<{ items: SpaceAsset[]; pagination: Pagination }>(assetsResponse, "读取图片资产失败"),
      ]);
      if (controller.signal.aborted || generation !== generationRef.current) return false;
      setMeta(nextMeta);
      jobsRef.current = nextJobs.items;
      setJobs(nextJobs.items);
      setJobsPagination(nextJobs.pagination);
      setAssets(nextAssets.items);
      setAssetsPagination(nextAssets.pagination);
      alignDraftWithMeta(nextMeta);
      const pendingSubmission = submissionRef.current;
      if (pendingSubmission?.acceptedJobId && nextJobs.items.some((item) => item.id === pendingSubmission.acceptedJobId)) {
        submissionRef.current = null;
      }
      setSyncWarning("");
      return true;
    } catch (reason) {
      if (controller.signal.aborted || generation !== generationRef.current) return false;
      const message = reason instanceof Error ? reason.message : "AI 空间加载失败";
      if (options.quiet) {
        setSyncWarning(submissionRef.current?.acceptedJobId
          ? `任务已经受理，但状态同步失败：${message}。当前任务仍保留在列表中；在当前页面重新同步或重试相同内容不会创建重复任务。`
          : `状态同步失败：${message}。当前仍显示上一次成功读取的任务与图片。`);
      } else {
        setError(message);
      }
      return false;
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (generation === generationRef.current) { setLoading(false); setRefreshing(false); }
    }
  }, [alignDraftWithMeta, favoritesOnly]);

  useEffect(() => {
    const timer = window.setTimeout(() => void loadWorkspace(), 0);
    return () => {
      window.clearTimeout(timer);
      controllerRef.current?.abort();
      assetsPageControllerRef.current?.abort();
      generationRef.current += 1;
      assetsPageGenerationRef.current += 1;
    };
  }, [loadWorkspace]);

  const hasActiveJob = jobs.some((job) => job.status === "queued" || job.status === "running");
  const pollActiveJobs = useCallback(async () => {
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    try {
      const response = await fetch("/api/ai/space/jobs?page=1&pageSize=20", { cache: "no-store", signal: controller.signal });
      const payload = await readJson<{ items: SpaceJob[]; pagination: Pagination }>(response, "读取生成任务失败");
      if (controller.signal.aborted || generation !== generationRef.current) return;
      jobsRef.current = payload.items;
      setJobs(payload.items);
      setJobsPagination(payload.pagination);
      const pendingSubmission = submissionRef.current;
      if (pendingSubmission?.acceptedJobId && payload.items.some((item) => item.id === pendingSubmission.acceptedJobId)) {
        submissionRef.current = null;
      }
      if (!payload.items.some((job) => job.status === "queued" || job.status === "running")) {
        await loadWorkspace({ quiet: true });
      }
    } catch (reason) {
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setSyncWarning(`任务状态轮询失败：${reason instanceof Error ? reason.message : "请手动重新同步"}。`);
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
    }
  }, [loadWorkspace]);

  useEffect(() => {
    if (!hasActiveJob || loading || refreshing) return;
    let disposed = false;
    let timer = 0;
    const tick = async () => {
      await pollActiveJobs();
      if (!disposed) timer = window.setTimeout(() => void tick(), 4_000);
    };
    timer = window.setTimeout(() => void tick(), 4_000);
    return () => { disposed = true; window.clearTimeout(timer); };
  }, [hasActiveJob, loading, pollActiveJobs, refreshing]);

  const sceneTemplates = useMemo(
    () => meta?.templates.filter((item) => item.scene === draft.scene && item.isEnabled) ?? [],
    [draft.scene, meta?.templates],
  );
  const selectedTemplate = sceneTemplates.find((item) => item.id === draft.templateId) ?? null;
  const activeScene = meta?.scenes.find((item) => item.id === draft.scene) ?? null;
  const sceneProfiles = admittedProfiles(meta?.profiles, selectedTemplate);
  const hasAdmittedProfile = sceneProfiles.some((item) => item.id === draft.modelProfileId);

  const searchReferences = async () => {
    setRefLoading(true);
    setRefWarnings([]);
    try {
      const qs = new URLSearchParams({ kind: refKind, q: refQuery.trim(), limit: "12" });
      const res = await fetch(`/api/ai/space/references?${qs.toString()}`, { cache: "no-store" });
      const payload = await readJson<{ items: SpaceReferenceImage[]; warnings?: string[] }>(res, "拉取参考图失败");
      setRefCandidates(payload.items || []);
      setRefWarnings(payload.warnings || []);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "拉取参考图失败");
    } finally {
      setRefLoading(false);
    }
  };

  const createDefaultSceneTemplate = async () => {
    if (!meta?.permissions.canManage || creatingTpl) return;
    const sceneMeta = meta.scenes.find((s) => s.id === draft.scene);
    if (!sceneMeta) return;
    setCreatingTpl(true);
    setError("");
    setNotice("");
    try {
      const promptMap: Record<SceneId, string> = {
        product_main: "为{brand}{product_name}（SKU：{sku}）生成纯净电商商品主图，居中构图。可核验卖点：{selling_points}。",
        sku_spec: "为{brand}{product_name}（SKU：{sku}）生成清晰 SKU 规格图，纯净白底或微场景，准确呈现单品容量、颜色与结构差异。可核验卖点：{selling_points}。",
        product_detail: "为{brand}{product_name}（SKU：{sku}）生成卖点详情图，突出材质工艺与可核验卖点：{selling_points}。",
        promotion: "为{brand}{product_name}（SKU：{sku}）生成活动视觉图，保留商品主体与活动文案安全留白。可核验卖点：{selling_points}。",
        buyer_show_draft: "为{brand}{product_name}（SKU：{sku}）生成室内实景摆放氛围内部参考草稿，无真人出镜，仅展示商品陈列。可核验卖点：{selling_points}。",
      };
      const res = await fetch("/api/ai/space/templates", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          scene: sceneMeta.id,
          name: `${sceneMeta.label}默认模板`,
          promptTemplate: promptMap[sceneMeta.id],
          size: sceneMeta.defaultSize,
          isEnabled: true,
          isDefault: true,
        }),
      });
      await readJson(res, "创建默认模板失败");
      setNotice(`已创建「${sceneMeta.label}默认模板」，请在「AI 管理」中确认模型已完成该场景尺寸测试后即可生成。`);
      await loadWorkspace({ quiet: true });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "创建默认模板失败");
    } finally {
      setCreatingTpl(false);
    }
  };

  const toggleReference = (candidate: SpaceReferenceImage) => {
    setDraft((current) => {
      const exists = current.referenceImages.some((r) => r.imageUrl === candidate.imageUrl);
      if (exists) {
        return { ...current, referenceImages: current.referenceImages.filter((r) => r.imageUrl !== candidate.imageUrl) };
      }
      if (current.referenceImages.length >= 4) return current;
      return {
        ...current,
        referenceImages: [
          ...current.referenceImages,
          { source: candidate.source, imageUrl: candidate.imageUrl, label: candidate.productName || candidate.sku || "" },
        ],
      };
    });
  };

  const chooseScene = (scene: SceneId) => {
    const candidates = meta?.templates.filter((item) => item.scene === scene && item.isEnabled) ?? [];
    const template = candidates.find((item) => item.isDefault) ?? candidates[0];
    setDraft((current) => ({
      ...current,
      scene,
      templateId: template?.id ?? "",
      modelProfileId: chooseProfile(admittedProfiles(meta?.profiles, template), template?.modelProfileId ?? "", current.modelProfileId),
    }));
  };

  const chooseSceneWithKeyboard = (event: KeyboardEvent<HTMLButtonElement>, current: SceneId) => {
    if (!(event.key === "ArrowLeft" || event.key === "ArrowRight" || event.key === "Home" || event.key === "End")) return;
    const scenes = meta?.scenes ?? [];
    if (scenes.length === 0) return;
    event.preventDefault();
    const index = scenes.findIndex((scene) => scene.id === current);
    const next = event.key === "Home"
      ? scenes[0]!
      : event.key === "End"
        ? scenes.at(-1)!
        : scenes[(index + (event.key === "ArrowRight" ? 1 : -1) + scenes.length) % scenes.length]!;
    chooseScene(next.id);
    window.setTimeout(() => document.getElementById(`ai-space-scene-${next.id}`)?.focus(), 0);
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!meta?.permissions.canGenerate || submitting || !hasAdmittedProfile) return;
    const requestBody = {
      scene: draft.scene,
      templateId: draft.templateId,
      modelProfileId: draft.modelProfileId,
      productName: draft.productName.trim(),
      brand: draft.brand.trim(),
      sku: draft.sku.trim(),
      sellingPoints: draft.sellingPoints.trim(),
      additionalInstructions: draft.additionalInstructions.trim(),
      ...(draft.referenceImages.length > 0
        ? {
            referenceImages: draft.referenceImages.slice(0, 4).map((ref) => ({
              source: ref.source,
              imageUrl: ref.imageUrl,
              label: ref.label || ref.productName || ref.sku || "",
            })),
          }
        : {}),
      count: draft.count,
    };
    const signature = JSON.stringify(requestBody);
    const prior = submissionRef.current;
    const recoveringAcceptedJob = prior?.signature === signature && Boolean(prior.acceptedJobId);
    const confirmation = recoveringAcceptedJob
      ? `重新确认“${requestBody.productName}”的同一生成请求吗？系统会沿用已受理任务，不会创建新的付费任务。`
      : `确认提交生成 ${requestBody.count} 张图片吗？图片模型供应商可能按实际生成数量计费；取消任务也无法撤回已经派发的一张。`;
    if (!window.confirm(confirmation)) return;
    setSubmitting(true); setError(""); setNotice("");
    if (!recoveringAcceptedJob) setSyncWarning("");
    const clientRequestId = prior?.signature === signature ? prior.clientRequestId : crypto.randomUUID();
    submissionRef.current = {
      signature,
      clientRequestId,
      ...(recoveringAcceptedJob && prior?.acceptedJobId ? { acceptedJobId: prior.acceptedJobId } : {}),
    };
    try {
      const response = await fetch("/api/ai/space/jobs", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ ...requestBody, clientRequestId }),
      });
      const payload = await readJson<{ item: SpaceJob; replayed: boolean }>(response, "创建图片生成任务失败");
      submissionRef.current = { signature, clientRequestId, acceptedJobId: payload.item.id };
      upsertAcceptedJob(payload.item, payload.replayed);
      setNotice(payload.replayed
        ? "已恢复同一生成请求，没有创建新的付费任务。"
        : `任务已受理：共 ${payload.item.requestedCount} 张图片，后台将按顺序生成。`);
      await loadWorkspace({ quiet: true });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "创建图片生成任务失败");
    } finally {
      setSubmitting(false);
    }
  };

  const cancelJob = async (job: SpaceJob) => {
    if (busyId || !window.confirm(`取消“${job.productName}”尚未派发的图片吗？正在生成的一张可能仍会完成。`)) return;
    setBusyId(job.id); setError(""); setNotice("");
    try {
      const response = await fetch(`/api/ai/space/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
      await readJson<{ item: SpaceJob }>(response, "取消生成任务失败");
      setNotice("已取消尚未派发的图片；已派发的生成不会重复提交。");
      await loadWorkspace({ quiet: true });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "取消生成任务失败");
    } finally {
      setBusyId("");
    }
  };

  const toggleFavorite = async (asset: SpaceAsset) => {
    if (busyId) return;
    setBusyId(asset.id); setError("");
    try {
      const response = await fetch(`/api/ai/space/assets/${encodeURIComponent(asset.id)}`, {
        method: "PATCH",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ favorite: !asset.favorite }),
      });
      const payload = await readJson<{ item: SpaceAsset }>(response, "更新收藏失败");
      setAssets((current) => favoritesOnly && !payload.item.favorite
        ? current.filter((item) => item.id !== asset.id)
        : current.map((item) => item.id === asset.id ? payload.item : item));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "更新收藏失败");
    } finally {
      setBusyId("");
    }
  };

  const changeFavoritesFilter = (next: boolean) => {
    favoritesOnlyRef.current = next;
    assetsPageControllerRef.current?.abort();
    assetsPageGenerationRef.current += 1;
    setFavoritesOnly(next);
    void loadWorkspace({ quiet: true, favorites: next });
  };

  const loadMoreAssets = async () => {
    if (!assetsPagination.hasMore || refreshing) return;
    const generation = ++assetsPageGenerationRef.current;
    assetsPageControllerRef.current?.abort();
    const controller = new AbortController();
    assetsPageControllerRef.current = controller;
    const favoritesAtStart = favoritesOnlyRef.current;
    setRefreshing(true); setError("");
    try {
      const nextPage = assetsPagination.page + 1;
      const response = await fetch(`/api/ai/space/assets?page=${nextPage}&pageSize=24${favoritesAtStart ? "&favorites=1" : ""}`, { cache: "no-store", signal: controller.signal });
      const payload = await readJson<{ items: SpaceAsset[]; pagination: Pagination }>(response, "读取更多图片失败");
      if (controller.signal.aborted || generation !== assetsPageGenerationRef.current || favoritesOnlyRef.current !== favoritesAtStart) return;
      setAssets((current) => {
        const merged = new Map(current.map((item) => [item.id, item]));
        payload.items.forEach((item) => merged.set(item.id, item));
        return [...merged.values()];
      });
      setAssetsPagination(payload.pagination);
    } catch (reason) {
      if (controller.signal.aborted || generation !== assetsPageGenerationRef.current) return;
      setError(reason instanceof Error ? reason.message : "读取更多图片失败");
    } finally {
      if (assetsPageControllerRef.current === controller) assetsPageControllerRef.current = null;
      if (generation === assetsPageGenerationRef.current) setRefreshing(false);
    }
  };

  if (loading && !meta) return <section className="panel data-state" role="status"><span className="state-spinner" /><strong>正在打开 AI 空间</strong><p>正在读取场景、任务和私有图片资产…</p></section>;

  return <section className="ai-space-workspace">
    <article className="panel ai-space-hero data-refresh-region" aria-busy={refreshing}>
      <div>
        <span className="eyebrow">AI SPACE · PRODUCT VISUALS</span>
        <h2>把商品信息变成可控的电商视觉</h2>
        <p>选择场景、模板和独立图片模型后提交。任务在后台串行执行，图像经完整 PNG 校验落库后进入私有资产库，保留模型实际输出分辨率。</p>
      </div>
      <div className="ai-space-hero-actions">
        <span><strong>{jobsPagination.total}</strong> 个任务</span>
        <span><strong>{assetsPagination.total}</strong> 张图片</span>
        <button type="button" className="secondary-button" onClick={() => void loadWorkspace({ quiet: true })} disabled={refreshing}>{refreshing ? "同步中…" : "同步状态"}</button>
      </div>
    </article>

    {error && <div className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>AI 空间操作失败</strong><p>{error}</p></div></div>}
    {notice && <div className="inventory-feedback inventory-feedback-success" role="status"><span>✓</span><div><strong>任务已受理</strong><p>{notice}</p></div></div>}
    {syncWarning && <div className="inventory-feedback inventory-feedback-warning" role="status"><span>!</span><div><strong>任务已保留，状态同步待恢复</strong><p>{syncWarning}</p></div><button type="button" className="row-action" disabled={refreshing} onClick={() => void loadWorkspace({ quiet: true })}>{refreshing ? "同步中…" : "重新同步"}</button></div>}

    <div className="ai-space-create-grid">
      <article className="panel ai-space-scene-panel">
        <div className="section-header"><div><h3>1. 选择生成场景</h3><p>覆盖主图、SKU 规格图、卖点详情、活动视觉及内部买家秀草稿（5 场景），支持拉取自家白底图与竞品参考图。</p></div></div>
        <div className="ai-space-scenes" role="radiogroup" aria-label="图片生成场景">
          {(meta?.scenes ?? []).map((scene) => <button key={scene.id} id={`ai-space-scene-${scene.id}`} type="button" role="radio" aria-checked={draft.scene === scene.id} tabIndex={draft.scene === scene.id ? 0 : -1} className={draft.scene === scene.id ? "active" : ""} onClick={() => chooseScene(scene.id)} onKeyDown={(event) => chooseSceneWithKeyboard(event, scene.id)}>
            <span aria-hidden="true">{scene.id === "product_main" ? "◇" : scene.id === "sku_spec" ? "◫" : scene.id === "product_detail" ? "▤" : scene.id === "buyer_show_draft" ? "⚑" : "✦"}</span>
            <strong>{scene.label}</strong>
            <small>{scene.description}</small>
          </button>)}
        </div>
        {draft.scene === "buyer_show_draft" && <div className="inventory-feedback inventory-feedback-warning" role="status"><span>!</span><div><strong>买家秀内部草稿风险提示</strong><p>本场景生成图仅供内部陈列与氛围构思参考，严禁直接对外发布为真实消费者评价或真人代言图。</p></div></div>}
        <div className="ai-space-safety"><span>安全边界</span><p>{meta?.safetyNotice ?? "禁止请求虚构背书、认证、价格或销量；生成物仅作草稿并须人工复核。"}</p></div>
      </article>

      <article className="panel ai-space-create-panel">
        <div className="section-header"><div><h3>2. 填写商品信息</h3><p>提示词由模板渲染并附加安全约束；后台每次只向供应商请求一张。</p></div></div>
        <form className="ai-space-form" onSubmit={(event) => void submit(event)}>
          <label><span>商品名称 *</span><input required maxLength={200} value={draft.productName} onChange={(event) => setDraft((current) => ({ ...current, productName: event.target.value }))} placeholder="例如：商用全自动切片机" /></label>
          <label><span>品牌</span><input maxLength={100} value={draft.brand} onChange={(event) => setDraft((current) => ({ ...current, brand: event.target.value }))} placeholder="例如：志高" /></label>
          <label><span>SKU</span><input maxLength={120} value={draft.sku} onChange={(event) => setDraft((current) => ({ ...current, sku: event.target.value }))} placeholder="用于资产检索，不会凭空展示" /></label>
          <label><span>生成数量</span><select value={draft.count} onChange={(event) => setDraft((current) => ({ ...current, count: Number(event.target.value) }))}>{Array.from({ length: meta?.limits.maximumImages ?? 4 }, (_, index) => <option key={index + 1} value={index + 1}>{index + 1} 张</option>)}</select></label>
          <label className="ai-space-form-wide"><span>可核验卖点</span><textarea maxLength={800} value={draft.sellingPoints} onChange={(event) => setDraft((current) => ({ ...current, sellingPoints: event.target.value }))} placeholder="用分号分隔；不要填写尚未核实的参数、认证、价格或销量" /></label>
          <label className="ai-space-form-wide"><span>补充构图要求</span><textarea maxLength={800} value={draft.additionalInstructions} onChange={(event) => setDraft((current) => ({ ...current, additionalInstructions: event.target.value }))} placeholder="例如：左侧柔光，右侧保留活动文案留白" /></label>
          <div className="ai-space-form-wide" style={{ border: "1px solid var(--border, #e5e7eb)", borderRadius: 8, padding: 10 }}>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginBottom: 6 }}>
              <strong>多参考图选择（最多 4 张 · 已选 {draft.referenceImages.length}/4）</strong>
              <select value={refKind} onChange={(e) => setRefKind(e.target.value as "all" | "own_sku" | "market_competitor")}>
                <option value="all">全部参考源（自家+竞品）</option>
                <option value="own_sku">自家 SKU 白底/主图</option>
                <option value="market_competitor">市场竞品参考图</option>
              </select>
              <input value={refQuery} onChange={(e) => setRefQuery(e.target.value)} placeholder="按 SKU / 商品名搜索" />
              <button type="button" className="secondary-button" disabled={refLoading} onClick={() => void searchReferences()}>
                {refLoading ? "拉取中…" : "自动拉取参考图"}
              </button>
            </div>
            <small style={{ display: "block", opacity: 0.75, marginBottom: 8 }}>
              已选站内高清缓存图将在提交时自动读取真实图片字节，通过图片模型 <code>/images/edits</code> 接口执行多参考图生图。
            </small>
            {refWarnings.length > 0 && (
              <div className="inventory-feedback inventory-feedback-warning" role="status" style={{ marginBottom: 8 }}>
                <span>!</span>
                <div>{refWarnings.join("；")}</div>
              </div>
            )}
            {draft.referenceImages.length > 0 && (
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 8, paddingBottom: 8, borderBottom: "1px dashed var(--border, #e5e7eb)" }}>
                {draft.referenceImages.map((ref) => (
                  <div key={ref.imageUrl} style={{ display: "flex", alignItems: "center", gap: 6, border: "1px solid var(--primary, #2563eb)", borderRadius: 6, padding: "4px 8px", fontSize: 12 }}>
                    <img src={ref.imageUrl} alt={ref.label || "已选参考图"} style={{ width: 32, height: 32, objectFit: "contain", background: "#fff", borderRadius: 4 }} />
                    <span>{ref.source === "own_sku" ? "[自家]" : "[竞品]"} {(ref.label || "参考图").slice(0, 14)}</span>
                    <button type="button" aria-label="移除参考图" onClick={() => toggleReference(ref)} style={{ border: "none", background: "transparent", cursor: "pointer", fontWeight: 700 }}>×</button>
                  </div>
                ))}
              </div>
            )}
            {refCandidates.length > 0 && (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(210px, 1fr))", gap: 8 }}>
                {refCandidates.map((cand) => {
                  const picked = draft.referenceImages.some((r) => r.imageUrl === cand.imageUrl);
                  return (
                    <button
                      key={cand.imageUrl}
                      type="button"
                      className={picked ? "primary-button" : "secondary-button"}
                      style={{ display: "flex", alignItems: "center", gap: 8, textAlign: "left", padding: "6px 8px", fontSize: 12 }}
                      onClick={() => toggleReference(cand)}
                    >
                      <img src={cand.imageUrl} alt={cand.productName || "参考图"} style={{ width: 44, height: 44, objectFit: "contain", background: "#fff", borderRadius: 4, flexShrink: 0 }} />
                      <span style={{ overflow: "hidden", textOverflow: "ellipsis", display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical" }}>
                        {picked ? "✓ " : ""}{cand.source === "own_sku" ? "[自家]" : "[竞品]"} {cand.productName || cand.sku || "参考图"}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
          {meta?.permissions.canManage && sceneTemplates.length === 0 && (
            <div className="ai-space-form-wide inventory-feedback inventory-feedback-warning" role="status">
              <span>!</span>
              <div style={{ flex: 1 }}>
                <strong>当前场景尚未配置模板</strong>
                <p>点击右侧按钮可直接创建该场景默认模板，随后在「AI 管理」中完成该场景尺寸准入测试即可使用。</p>
              </div>
              <button type="button" className="secondary-button" disabled={creatingTpl} onClick={() => void createDefaultSceneTemplate()}>
                {creatingTpl ? "创建中…" : "一键创建默认模板"}
              </button>
            </div>
          )}
          <label><span>场景模板 *</span><select required value={draft.templateId} onChange={(event) => {
            const template = sceneTemplates.find((item) => item.id === event.target.value);
            const templateId = event.target.value;
            setDraft((current) => ({ ...current, templateId, modelProfileId: chooseProfile(admittedProfiles(meta?.profiles, template), template?.modelProfileId ?? "", current.modelProfileId) }));
          }}><option value="">请选择模板</option>{sceneTemplates.map((template) => <option key={template.id} value={template.id}>{template.name} · v{template.version}</option>)}</select></label>
          <label><span>图片生成模型 *</span><select required value={hasAdmittedProfile ? draft.modelProfileId : ""} onChange={(event) => setDraft((current) => ({ ...current, modelProfileId: event.target.value }))}><option value="">请选择模型</option>{sceneProfiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.name} · {profile.modelName}</option>)}</select></label>
          <div className="ai-space-submit-row ai-space-form-wide">
            <div><strong>{selectedTemplate?.size ?? "—"}</strong><small>模板输出尺寸 · 每日最多 {meta?.limits.maximumDailyImagesPerOwner ?? 40} 张</small></div>
            <button type="submit" className="primary-button" disabled={!meta?.permissions.canGenerate || submitting || !hasAdmittedProfile}>{submitting ? "正在提交…" : meta?.permissions.canGenerate ? `生成 ${draft.count} 张图片` : "当前身份仅可浏览"}</button>
          </div>
        </form>
        {meta && sceneProfiles.length === 0 && (
          <div className="ai-space-config-needed">
            <div>
              <strong>
                {meta.profiles.length > 0 && selectedTemplate
                  ? `当前场景与尺寸（${activeScene?.label ?? selectedTemplate.scene} · ${selectedTemplate.size}）尚未完成模型测试准入`
                  : "当前模板暂无可用图片模型"}
              </strong>
              <p>
                {meta.profiles.length > 0 && selectedTemplate
                  ? `已配置 ${meta.profiles.length} 个图片模型，但当前版本尚未测试「${activeScene?.label ?? selectedTemplate.scene} + ${selectedTemplate.size}」。请前往 AI 管理选择对应场景与尺寸点击「测试所选场景」，通过后即可在此下拉选择。`
                  : "管理员可在 AI 管理中配置 OpenAI Images 兼容端点，并测试该模板的场景与尺寸。"}
              </p>
            </div>
            {meta.permissions.canManage && <button type="button" className="secondary-button" onClick={onOpenManagement}>前往 AI 管理</button>}
          </div>
        )}
      </article>
    </div>

    <article className="panel ai-space-jobs">
      <div className="section-header"><div><h3>生成任务</h3><p>离开页面后任务仍会在后台继续；取消只影响尚未派发的图片。</p></div><span className="ai-space-live"><i />{hasActiveJob ? "后台处理中" : "队列空闲"}</span></div>
      <div className="ai-space-job-list">
        {jobs.length === 0 && <div className="ai-space-empty"><strong>还没有生成任务</strong><p>填写上方商品信息并提交，任务会出现在这里。</p></div>}
        {jobs.map((job) => {
          const settled = job.succeededCount + job.failedCount + job.cancelledCount;
          const progress = Math.round((settled / Math.max(1, job.requestedCount)) * 100);
          const active = job.status === "queued" || job.status === "running";
          return <section key={job.id} className="ai-space-job-card">
            <header><div><strong>{job.productName}</strong><small>{job.brand || "未填品牌"}{job.sku ? ` · ${job.sku}` : ""} · {job.templateName}</small></div><span className={`status ${job.status === "succeeded" ? "status-success" : job.status === "failed" ? "status-danger" : "status-warning"}`}>{statusText[job.status]}</span></header>
            <div className="ai-space-progress" role="progressbar" aria-label={`${job.productName}生成进度`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={progress}><span style={{ width: `${active ? Math.max(progress, 8) : progress}%` }} /></div>
            <div className="ai-space-job-meta"><span>{job.succeededCount} 成功</span><span>{job.failedCount} 失败</span><span>{job.cancelledCount} 取消</span><span>{job.modelProfileName} · {job.size}</span><time>{localDateTime(job.createdAt)}</time></div>
            {job.items.some((item) => item.errorMessage) && <p className="ai-space-job-error">{job.items.find((item) => item.errorMessage)?.errorMessage}</p>}
            {active && <button type="button" className="row-action danger" disabled={busyId === job.id} onClick={() => void cancelJob(job)}>{busyId === job.id ? "取消中…" : "取消未派发图片"}</button>}
          </section>;
        })}
      </div>
    </article>

    <article className="panel ai-space-library">
      <div className="section-header"><div><h3>私有图片资产</h3><p>仅任务创建者且当前数据范围覆盖提交快照时可查看或下载。</p></div><div className="segmented"><button type="button" className={!favoritesOnly ? "active" : ""} onClick={() => changeFavoritesFilter(false)}>全部</button><button type="button" className={favoritesOnly ? "active" : ""} onClick={() => changeFavoritesFilter(true)}>已收藏</button></div></div>
      <div className="ai-space-gallery">
        {assets.length === 0 && <div className="ai-space-empty"><strong>{favoritesOnly ? "还没有收藏图片" : "还没有可用图片"}</strong><p>只有通过格式、尺寸与 R2 回查的生成结果才会显示。</p></div>}
        {assets.map((asset) => <figure key={asset.id} className="ai-space-asset-card">
          <div className="ai-space-image-frame"><Image src={asset.contentUrl} alt={`${asset.productName} AI 生成视觉`} width={asset.width} height={asset.height} sizes="(max-width: 760px) 100vw, (max-width: 1180px) 33vw, 25vw" unoptimized /><button type="button" aria-label={asset.favorite ? "取消收藏" : "收藏图片"} className={asset.favorite ? "favorite active" : "favorite"} disabled={busyId === asset.id} onClick={() => void toggleFavorite(asset)}>★</button></div>
          <figcaption><div><strong>{asset.productName}</strong><small>AI 草稿 · 待人工复核 · {asset.width}×{asset.height} · {(asset.byteSize / 1024).toFixed(0)} KB · {localDateTime(asset.createdAt)}</small></div><a className="row-action" href={asset.contentUrl} download>下载</a></figcaption>
        </figure>)}
      </div>
      {assetsPagination.hasMore && <div className="operations-load-more"><button type="button" className="secondary-button" disabled={refreshing} onClick={() => void loadMoreAssets()}>{refreshing ? "加载中…" : `加载更多（${assets.length}/${assetsPagination.total}）`}</button></div>}
    </article>
  </section>;
}
