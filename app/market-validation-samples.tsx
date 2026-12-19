"use client";

/* eslint-disable @next/next/no-img-element -- JD product images are external audited sources. */

import { useCallback, useEffect, useRef, useState } from "react";

type Proposal = { itemId: string; skuCode: string; productName: string; imageUrl: string };
type Sample = { id: string; skuCode: string; productName: string; imageUrl: string; goldSegment: string; usable: boolean };
type SampleSet = { category: string; segments: string[]; minimum: number; usable: number; proposals: Proposal[]; samples: Sample[] };
type Post = (body: Record<string, unknown>) => Promise<Record<string, unknown> | undefined>;

/** Labelling happens without showing the model's answer; otherwise the measured accuracy would flatter it. */
export default function MarketValidationSamples({ category, isAdmin, disabled, post }: { category: string; isAdmin: boolean; disabled: boolean; post: Post }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<SampleSet | null>(null);
  const [labels, setLabels] = useState<Record<string, string>>({});
  const [message, setMessage] = useState<{ text: string; failed: boolean } | null>(null);
  const [working, setWorking] = useState(false);
  const requestRef = useRef<AbortController | null>(null);

  const load = useCallback(async () => {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    setWorking(true);
    try {
      const response = await fetch("/api/market/annotations?" + new URLSearchParams({ view: "validation_samples", itemCategory: category }), { cache: "no-store", signal: controller.signal });
      const payload = await response.json().catch(() => null) as (SampleSet & { error?: string }) | null;
      if (controller.signal.aborted) return;
      if (!response.ok || !payload) throw new Error(payload?.error || "读取验证样本失败");
      setData(payload);
      setLabels({});
    } catch (reason) {
      if (!controller.signal.aborted) setMessage({ text: reason instanceof Error ? reason.message : "读取验证样本失败", failed: true });
    } finally {
      if (requestRef.current === controller) setWorking(false);
    }
  }, [category]);

  useEffect(() => {
    setData(null); setLabels({}); setMessage(null);
    if (open && category) void load();
    return () => requestRef.current?.abort();
  }, [open, category, load]);

  const run = async (task: () => Promise<string>) => {
    setWorking(true); setMessage(null);
    try { const text = await task(); await load(); setMessage({ text, failed: false }); }
    catch (reason) { setMessage({ text: reason instanceof Error ? reason.message : "保存验证样本失败", failed: true }); setWorking(false); }
  };
  const chosen = Object.entries(labels).filter(([, segment]) => segment);
  const locked = disabled || working || !isAdmin;

  return <details className="annotation-validation-samples" open={open} onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>确认验证样本{data ? `（已确认 ${data.usable} / ${data.minimum}）` : ""}</summary>
    {!category ? <p className="soft-text">请先在上方选择一个三级类目。</p> : <>
      <p className="annotation-filter-note">只看图选细分品类，不用管价格。这里不显示系统的判断，避免影响你的选择；拿不准的可以不选。{isAdmin ? "" : "仅管理员可确认样本。"}</p>
      {message && <p role={message.failed ? "alert" : "status"} className={message.failed ? "orange-text" : "green-text"}>{message.text}</p>}
      {!data && working && <p role="status">正在读取样本…</p>}
      {data && data.proposals.length > 0 && <>
        <div className="annotation-sample-grid">{data.proposals.map((item) => <article key={item.itemId}>
          <a href={`https://item.jd.com/${item.skuCode}.html`} target="_blank" rel="noreferrer" aria-label={`打开商品 ${item.productName || item.skuCode}`}><img src={item.imageUrl} alt={item.productName || item.skuCode} loading="lazy" /></a>
          <small title={item.productName}>{item.productName || item.skuCode}</small>
          <select aria-label={`${item.productName || item.skuCode} 的细分品类`} value={labels[item.itemId] ?? ""} disabled={locked} onChange={(event) => setLabels((current) => ({ ...current, [item.itemId]: event.target.value }))}><option value="">请选择</option>{data.segments.map((value) => <option key={value}>{value}</option>)}</select>
        </article>)}</div>
        <div className="annotation-actions"><button type="button" className="primary-button" disabled={locked || !chosen.length} onClick={() => void run(async () => { await post({ action: "save_validation_samples", category, samples: chosen.map(([itemId, segment]) => ({ itemId, segment })) }); return `已保存 ${chosen.length} 条样本`; })}>保存已选（{chosen.length}）</button></div>
      </>}
      {data && !data.proposals.length && <p className="soft-text">{data.usable >= data.minimum ? "样本已够，可以运行准确率验证。" : "没有更多可用的图片，请先完成该类目的识别。"}</p>}
      {data && data.samples.length > 0 && <details><summary>已确认的样本（{data.samples.length}）</summary><div className="annotation-sample-grid">{data.samples.map((item) => <article key={item.id}>
        <img src={item.imageUrl} alt={item.productName || item.skuCode} loading="lazy" /><small title={item.productName}>{item.productName || item.skuCode}</small>
        <strong>{item.goldSegment}</strong>{!item.usable && <small className="orange-text">品类已不在当前列表，不参与验证</small>}
        <button type="button" className="row-action" disabled={locked} onClick={() => void run(async () => { await post({ action: "remove_validation_sample", sampleId: item.id }); return "已移除 1 条样本"; })}>移除</button>
      </article>)}</div></details>}
    </>}
  </details>;
}
