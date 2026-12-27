"use client";

import {
  PAGE_OPTIONS, boundStores, canToggleCost, chooseJob, chooseMode, resultText, togglePage, toggleStore, warningText,
  JOB_PRESETS, type AccessForm, type AccessUser, type DataMode,
} from "@/lib/auth/access-form";
import { NO_COST_JOBS } from "@/lib/auth/page-catalog";

export type Role = { code: string; label: string; description: string; rank: number; permissions: string[]; version: number };
export type StoreOption = { storeKey: string; platform: string; name: string; enabled: boolean };

export function storeNamer(stores: StoreOption[]) {
  return (storeKey: string) => {
    const store = stores.find((item) => item.storeKey === storeKey);
    // With no list at all there is nothing to compare against.
    if (!store) return stores.length ? `${storeKey}（名单里没有）` : storeKey;
    return store.enabled ? store.name : `${store.name}（已停用）`;
  };
}

const Later = ({ children = "后续开放" }: { children?: string }) => <i className="perm-tag later">{children}</i>;

const DATA_MODES: ReadonlyArray<{ mode: DataMode; title: string; note: string }> = [
  { mode: "all", title: "不限制", note: "全部店铺和全部数据" },
  { mode: "scope", title: "按平台、渠道、仓库", note: "例如只看京东；会看到该平台全部店铺" },
  { mode: "store", title: "只看指定店铺", note: "只读，其他店和全公司数据都看不到" },
];

export default function AccessUserForm({ form, saved, roles, stores, saving, storesFailed, onChange, onSave, onUnbind, onGenerateEmail, onRetryStores, onRevokeSessions }: {
  form: AccessForm;
  saved: AccessUser | null;
  roles: Role[];
  stores: StoreOption[];
  saving: boolean;
  storesFailed: boolean;
  onRetryStores: () => void;
  onChange: (update: (value: AccessForm) => AccessForm) => void;
  onSave: () => void;
  onUnbind: () => void;
  onGenerateEmail: () => void;
  onRevokeSessions?: () => void;
}) {
  const storeName = storeNamer(stores);
  const bound = boundStores(saved).length > 0;
  const store = form.mode === "store";
  const warning = warningText(form, saved);
  const hasStore = form.stores.length > 0;
  // A disabled or unknown store is listed only for the account that already holds it.
  const held = new Set([...boundStores(saved), ...form.stores]);
  const listed = [
    ...stores.filter((item) => item.enabled || held.has(item.storeKey)),
    ...[...held].filter((key) => !stores.some((item) => item.storeKey === key))
      .map((key) => ({ storeKey: key, platform: "其他", name: key, enabled: false })),
  ];
  const platforms = [...new Set(listed.map((item) => item.platform))];
  const set = (patch: Partial<AccessForm>) => onChange((value) => ({ ...value, ...patch }));

  return <article className="panel settings-form perm-form">
    <div className="section-header"><div><h2>{saved ? `编辑用户权限：${saved.displayName}` : "新增系统用户"}</h2><p>角色、账号状态与数据范围在服务端统一生效</p></div></div>
    <div className="perm-result" aria-live="polite"><b>保存后的效果</b>{resultText(form, storeName)}</div>

    <div className="perm-sec">
      <h3>账号</h3>
      <p>停用后，这个人下一次打开页面就会被拒绝。店铺和页面设置会保留。</p>
      <div className="form-grid">
        <label><span>账号邮箱</span><input type="email" value={form.email} disabled={Boolean(saved)} onChange={(event) => set({ email: event.target.value })} /></label>
        <label><span>显示名称</span><input type="text" value={form.displayName} onChange={(event) => set({ displayName: event.target.value })} /></label>
        <label><span>应用角色{store ? "（绑定店铺的只能是查看者）" : ""}</span><select value={store ? "viewer" : form.role} disabled={store} onChange={(event) => set({ role: event.target.value })}>{roles.map((role) => <option key={role.code} value={role.code}>{role.label}</option>)}</select></label>
        <label><span>账号状态</span><select value={form.status} onChange={(event) => set({ status: event.target.value as AccessForm["status"] })}><option value="active">启用</option><option value="disabled">停用</option></select></label>
        <label><span>钉钉工号（staffId）</span><input type="text" value={form.dingtalkStaffId ?? ""} placeholder="登录和钉钉机器人共用，如 user1234" onChange={(event) => set({ dingtalkStaffId: event.target.value })} /></label>
      </div>
      <div className="toggle-row" style={{ marginTop: "10px" }}>
        <div>
          <strong>能用钉钉机器人</strong>
          <small>{store || form.role === "viewer" ? "查看者或店铺账号不能开启钉钉机器人；降为查看者前需先关闭。" : "需先填钉钉工号。角色、范围、启停实时以权限设置为准。"}</small>
        </div>
        <button
          type="button"
          role="switch"
          aria-label="能用钉钉机器人"
          aria-checked={form.botEnabled === true}
          className={`toggle ${form.botEnabled ? "on" : ""}`}
          disabled={(!form.botEnabled && (store || form.role === "viewer" || !(form.dingtalkStaffId ?? "").trim()))}
          onClick={() => onChange((value) => ({ ...value, botEnabled: !value.botEnabled }))}
        ><i /></button>
      </div>
      {!saved && <p className="hint">同事没有邮箱？<button type="button" className="secondary-button" onClick={onGenerateEmail}>自动生成账号名</button></p>}
    </div>

    <div className="perm-sec">
      <h3>能看哪些数据</h3>
      <p>三选一。前两种是现有的方式，第三种是给同事用的。</p>
      <div className="perm-choice" role="radiogroup" aria-label="能看哪些数据">
        {DATA_MODES.map((option) => {
          const locked = bound && option.mode !== "store";
          return <label key={option.mode} className={`${form.mode === option.mode ? "on" : ""} ${locked ? "off" : ""}`}>
            <input type="radio" name="access-data-mode" checked={form.mode === option.mode} disabled={locked} onChange={() => onChange((value) => chooseMode(value, option.mode))} />
            <span><strong>{option.title}</strong><small>{option.note}</small></span>
          </label>;
        })}
      </div>
      {bound && <div className="perm-note lock">
        <span>这个账号已绑定店铺，不能直接改成前两种。可以换店；要改成别的，先解除绑定。</span>
        <button type="button" className="secondary-button perm-danger" disabled={saving} onClick={onUnbind}>解除店铺绑定</button>
      </div>}
      {form.mode === "scope" && <>
        <div className="perm-block form-grid">
          <label><span>允许平台</span><textarea rows={2} value={form.platforms} placeholder="多个值用逗号分隔" onChange={(event) => set({ platforms: event.target.value })} /></label>
          <label><span>允许渠道</span><textarea rows={2} value={form.channels} placeholder="多个值用逗号分隔" onChange={(event) => set({ channels: event.target.value })} /></label>
          <label><span>允许仓库</span><textarea rows={2} value={form.warehouses} placeholder="多个值用逗号分隔" onChange={(event) => set({ warehouses: event.target.value })} /></label>
        </div>
        <p className="hint">某一项留空，表示这一项无权访问。</p>
      </>}
      {store && <div className="perm-block">
        {storesFailed && <p className="hint">店铺名单没读到。<button type="button" className="secondary-button" onClick={onRetryStores}>重试</button></p>}
        <div className="perm-stores">
          {platforms.map((platform) => <fieldset key={platform}><legend>{platform}</legend>
            {listed.filter((item) => item.platform === platform).map((item) => <label className="perm-pick" key={item.storeKey}>
              <input type="checkbox" checked={form.stores.includes(item.storeKey)} onChange={(event) => onChange((value) => toggleStore(value, item.storeKey, event.target.checked))} />
              <span>{storeName(item.storeKey)}</span>
            </label>)}
          </fieldset>)}
        </div>
        <p className="hint">京东自营、拼多多、抖店、1688、淘工厂暂时不能分配给同事。</p>
      </div>}
    </div>

    <div className="perm-sec">
      <h3>能打开哪些页面</h3>
      {store ? <>
        <p>没勾的页面一律打不开。点岗位会按常用设置填好，可以再改。</p>
        <div className="perm-jobs"><span>岗位：</span>
          {Object.keys(JOB_PRESETS).map((job) => <button type="button" key={job} className={`secondary-button ${form.job === job ? "on" : ""}`} aria-pressed={form.job === job} onClick={() => onChange((value) => chooseJob(value, job))}>{job}</button>)}
        </div>
        {PAGE_OPTIONS.map((page) => <label className={`perm-pick ${hasStore ? "" : "off"}`} key={page.id}>
          <input type="checkbox" checked={form.pages.includes(page.id)} disabled={!hasStore} onChange={(event) => onChange((value) => togglePage(value, page.id, event.target.checked))} />
          <span>{page.label}<Later>{`后续开放 · ${page.batch}`}</Later>{page.note && <small>{page.note}</small>}</span>
        </label>)}
        <p className="hint">可以先设好。页面和钉钉登录上线之前，同事还用不了。库存、市场、财报、搜索、导入和 AI 不对同事开放。</p>
      </> : <p>{form.mode === "all" ? "由应用角色决定，不能逐页设置。" : "由应用角色和数据范围决定，不能逐页设置。"}逐页设置只用于“只看指定店铺”的账号。</p>}
    </div>

    <div className="perm-sec">
      <h3>成本和毛利{store && <Later />}</h3>
      {store ? <div className="toggle-row">
        <div><strong>可以看本店成本和毛利</strong><small>{NO_COST_JOBS.includes(form.job) ? `${form.job}不看成本，不能打开。` : "只看本店的。第二批开放品类分析后才有内容。"}</small></div>
        <button type="button" role="switch" aria-label="可以看本店成本和毛利" aria-checked={form.cost && hasStore} className={`toggle ${form.cost && hasStore ? "on" : ""}`} disabled={!canToggleCost(form)} onClick={() => onChange((value) => ({ ...value, cost: !value.cost }))}><i /></button>
      </div> : <p>{form.mode === "all" ? "能看。" : "随数据范围一起开放，不能单独关。"}单独的成本开关只用于“只看指定店铺”的账号。</p>}
    </div>

    <div className="perm-sec">
      <h3>登录会话</h3>
      <p>停用、换店、改权限会自动撤销全部会话；丢失电脑可立即全部踢下线。</p>
      <button type="button" className="secondary-button perm-danger" disabled={saving || !saved || !onRevokeSessions} onClick={() => onRevokeSessions?.()}>全部踢下线</button>
    </div>

    <div className="perm-sec">
      {warning && <div className="perm-note warn">{warning}</div>}
      <label className="perm-reason"><span>变更原因</span><textarea rows={2} maxLength={200} required value={form.reason} placeholder="必填，1—200 字" onChange={(event) => set({ reason: event.target.value })} /></label>
    </div>
    <footer className="form-actions">
      <span>{saved ? `当前版本 ${form.expectedVersion ?? "—"}` : "保存后立即生效"}</span>
      <button type="button" className="primary-button" disabled={saving || !form.email.trim() || !form.displayName.trim() || !form.reason.trim()} onClick={onSave}>{saving ? "保存中…" : "保存并审计"}</button>
    </footer>
  </article>;
}
