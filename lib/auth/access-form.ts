/**
 * The permission settings form: what a saved account means, and what may be sent
 * back. The server enforces every rule again; this keeps the page from sending
 * something that would be refused or would not do what the person expects.
 */
import { NO_COST_JOBS, isPageId, type PageId } from "@/lib/auth/page-catalog";

export type AccessScope = { warehouses: string[]; channels: string[]; platforms: string[]; stores?: string[] } | null;

export type AccessUser = {
  email: string;
  displayName: string;
  role: string;
  status: "active" | "disabled";
  scope: AccessScope;
  version: number;
  updatedAt: string;
  jobLabel?: string;
  pages?: string[];
  canViewCost?: boolean;
  dingtalkCorpId?: string;
  dingtalkStaffId?: string;
  botEnabled?: boolean;
  dingtalkLinked?: boolean;
};

/** all: no limit; scope: platforms, channels, warehouses; store: named stores only. */
export type DataMode = "all" | "scope" | "store";

export type AccessForm = {
  email: string;
  displayName: string;
  role: string;
  status: "active" | "disabled";
  mode: DataMode;
  platforms: string;
  channels: string;
  warehouses: string;
  stores: string[];
  job: string;
  pages: PageId[];
  cost: boolean;
  reason: string;
  expectedVersion?: number;
  savedLists?: Record<ListKey, string[]>;
  hadBoundStores?: boolean;
  dingtalkCorpId?: string;
  dingtalkStaffId?: string;
  botEnabled?: boolean;
};

type ListKey = "platforms" | "channels" | "warehouses";

// A new account starts with stores only and none chosen: saved as it is, it sees nothing.
export const EMPTY_FORM: AccessForm = {
  email: "", displayName: "", role: "viewer", status: "active", mode: "store",
  platforms: "", channels: "", warehouses: "", stores: [], job: "", pages: [], cost: false, reason: "",
};

export const PAGE_OPTIONS: ReadonlyArray<{ id: PageId; label: string; note: string; batch: "第一批" | "第二批" }> = [
  { id: "store-panorama", label: "店铺分析", note: "网店分析里的单店全景", batch: "第一批" },
  { id: "cs-manager", label: "客服管家", note: "只有京东数据", batch: "第一批" },
  { id: "sales-category", label: "品类分析", note: "含成本和毛利，按下面的开关显示", batch: "第二批" },
  { id: "product-performance", label: "商品表现", note: "", batch: "第二批" },
  { id: "promotion", label: "推广分析", note: "", batch: "第二批" },
];

export const JOB_PRESETS: Record<string, { pages: PageId[]; cost: boolean }> = {
  店长: { pages: ["store-panorama", "cs-manager"], cost: true },
  推广: { pages: ["store-panorama"], cost: false },
  客服: { pages: ["cs-manager"], cost: false },
};

export const KEEP_ONE_STORE = "已绑定店铺的账号至少要留一家。要全部去掉，请用“解除店铺绑定”。";

const emptyScope = () => ({ warehouses: [] as string[], channels: [] as string[], platforms: [] as string[] });

export function listValue(value: string): string[] {
  return [...new Set(value.split(/[，,\n]/).map((item) => item.trim()).filter(Boolean))];
}

/** A saved name may itself contain a comma or a line break, so untouched text is not split again. */
export function formList(form: AccessForm, key: ListKey): string[] {
  const saved = form.savedLists?.[key];
  return saved && form[key] === saved.join("，") ? saved : listValue(form[key]);
}

export function boundStores(user: AccessUser | null): string[] {
  return user?.scope?.stores ?? [];
}

export function formFromUser(user: AccessUser): AccessForm {
  const scope = user.scope;
  const nothing = scope !== null && !scope.platforms.length && !scope.channels.length && !scope.warehouses.length;
  // A viewer limited to nothing is a colleague still waiting for a store.
  const mode: DataMode = scope === null ? "all" : scope.stores || (nothing && user.role === "viewer") ? "store" : "scope";
  return {
    email: user.email,
    displayName: user.displayName,
    role: user.role,
    status: user.status,
    mode,
    platforms: scope?.platforms.join("，") ?? "",
    channels: scope?.channels.join("，") ?? "",
    warehouses: scope?.warehouses.join("，") ?? "",
    stores: [...(scope?.stores ?? [])],
    job: user.jobLabel ?? "",
    pages: (user.pages ?? []).filter(isPageId),
    cost: user.canViewCost === true,
    reason: "",
    expectedVersion: user.version,
    savedLists: { platforms: [...(scope?.platforms ?? [])], channels: [...(scope?.channels ?? [])], warehouses: [...(scope?.warehouses ?? [])] },
    hadBoundStores: Boolean(scope?.stores?.length),
    dingtalkCorpId: user.dingtalkCorpId ?? "",
    dingtalkStaffId: user.dingtalkStaffId ?? "",
    botEnabled: user.botEnabled === true,
  };
}

export function chooseMode(form: AccessForm, mode: DataMode): AccessForm {
  // The role is left alone: store mode shows and sends viewer, so looking and going back changes nothing.
  return { ...form, mode };
}

export function chooseJob(form: AccessForm, job: string): AccessForm {
  const preset = JOB_PRESETS[job];
  if (!preset) return { ...form, job };
  const hasStore = form.stores.length > 0;
  return { ...form, job, pages: hasStore ? [...preset.pages] : form.pages, cost: preset.cost };
}

export function toggleStore(form: AccessForm, storeKey: string, checked: boolean): AccessForm {
  const stores = checked ? [...form.stores, storeKey] : form.stores.filter((key) => key !== storeKey);
  // Swapping stores passes through "none ticked"; the cost choice survives it.
  if (!stores.length) return { ...form, stores };
  // Only apply job presets when ticking the first store on an account that had no bound stores when opened.
  const preset = checked && !form.hadBoundStores && !form.stores.length && !form.pages.length ? JOB_PRESETS[form.job] : undefined;
  return preset ? { ...form, stores, pages: [...preset.pages], cost: preset.cost } : { ...form, stores };
}

export function togglePage(form: AccessForm, page: PageId, checked: boolean): AccessForm {
  return { ...form, pages: PAGE_OPTIONS.map((option) => option.id).filter((id) => id === page ? checked : form.pages.includes(id)) };
}

/** Only a shop manager is offered the switch; it can always be turned off. */
export function canToggleCost(form: AccessForm): boolean {
  if (!form.stores.length) return false;
  return form.cost || (form.job !== "" && !NO_COST_JOBS.includes(form.job));
}

export type Submission = { problem: string } | { payload: Record<string, unknown> };

export function buildSubmission(form: AccessForm, saved: AccessUser | null): Submission {
  const bound = boundStores(saved).length > 0;
  if (bound && form.mode !== "store") return { problem: "这个账号已绑定店铺，不能直接改成其他范围。请先解除店铺绑定。" };
  if (bound && !form.stores.length) return { problem: KEEP_ONE_STORE };
  const store = form.mode === "store";
  const withStores = store && form.stores.length > 0;
  const scope = form.mode === "all" ? null
    : form.mode === "scope"
      ? { warehouses: formList(form, "warehouses"), channels: formList(form, "channels"), platforms: formList(form, "platforms") }
      : { ...emptyScope(), ...(withStores ? { stores: [...form.stores] } : {}) };
  const identityFields: Record<string, unknown> = {};
  const nextStaffId = (form.dingtalkStaffId ?? "").trim();
  const nextCorpId = (form.dingtalkCorpId ?? "").trim();
  const nextBot = form.botEnabled === true;
  if (nextStaffId !== (saved?.dingtalkStaffId ?? "") || (saved?.dingtalkLinked && nextStaffId === "")) {
    identityFields.dingtalkStaffId = nextStaffId;
  }
  if (nextCorpId !== (saved?.dingtalkCorpId ?? "") && nextCorpId) {
    identityFields.dingtalkCorpId = nextCorpId;
  }
  if (nextBot !== (saved?.botEnabled === true)) {
    identityFields.botEnabled = nextBot;
  }
  return {
    payload: {
      email: form.email.trim().toLowerCase(),
      displayName: form.displayName.trim(),
      role: store ? "viewer" : form.role,
      status: form.status,
      scope,
      reason: form.reason.trim(),
      // The server refuses these three on any account without a store.
      ...(withStores ? { jobLabel: form.job, pages: form.pages, canViewCost: form.cost } : {}),
      ...identityFields,
      ...(saved ? { expectedVersion: form.expectedVersion } : {}),
    },
  };
}

export function needsUnrestrictedConfirm(form: AccessForm, saved: AccessUser | null): boolean {
  return form.mode === "all" && (!saved || saved.scope !== null);
}

/** Built from the saved account, so unsaved edits in the form are not sent along. */
export function unbindPayload(saved: AccessUser, reason: string): Record<string, unknown> {
  return {
    displayName: saved.displayName,
    role: saved.role,
    status: "disabled",
    scope: emptyScope(),
    unbindStores: true,
    expectedVersion: saved.version,
    reason: reason.trim(),
  };
}

type NameOf = (storeKey: string) => string;

export function dataText(form: AccessForm, storeName: NameOf): string {
  if (form.mode === "all") return "全部数据";
  if (form.mode === "scope") {
    const parts = ([["平台", "platforms"], ["渠道", "channels"], ["仓库", "warehouses"]] as const)
      .map(([label, key]) => formList(form, key).length ? `${label} ${formList(form, key).join("、")}` : "").filter(Boolean);
    return parts.length ? `只看${parts.join("、")}` : "什么都看不到";
  }
  return form.stores.length ? `只看 ${form.stores.map(storeName).join("、")}` : "还没分配店铺";
}

export function resultText(form: AccessForm, storeName: NameOf): string {
  if (form.status === "disabled") return `账号停用，什么都打不开。${form.stores.length ? "店铺和页面设置保留着，改回启用就恢复。" : ""}`;
  if (form.mode === "all") return form.role === "admin" ? "能看全部数据和成本，能改系统设置和别人的权限。" : "能看全部店铺的数据，包括成本和毛利。";
  if (form.mode === "scope") return `${dataText(form, storeName)}。暂不支持限制范围的页面会打不开。`;
  if (!form.stores.length) return "还没分配店铺，什么都看不到。";
  const pages = PAGE_OPTIONS.filter((option) => form.pages.includes(option.id)).map((option) => option.label);
  return `${dataText(form, storeName)}；能打开${pages.length ? pages.join("、") : "的页面还没选，所以什么都打不开"}；${form.cost ? "能" : "不能"}看成本和毛利；不能修改任何数据。（要等钉钉登录和这些页面上线后才能用）`;
}

export function warningText(form: AccessForm, saved: AccessUser | null): string {
  if (form.mode === "store") {
    if (!form.stores.length) return boundStores(saved).length ? KEEP_ONE_STORE : "还没分配店铺。可以先保存，保存后这个账号什么都看不到。";
    return form.pages.length ? "" : "还没选页面，保存后这个账号什么都打不开。";
  }
  return form.mode === "all" && form.role !== "admin" ? "这个账号能看全部店铺、成本和毛利。给同事开账号请选“只看指定店铺”。" : "";
}

const ACTION_LABELS: Record<string, string> = {
  user_created: "新建账号",
  user_permissions_updated: "修改权限",
  d1_users_migrated: "迁移账号",
};

export const actionLabel = (action: string) => ACTION_LABELS[action] ?? action;

/** An account state as the audit keeps it; only the listed fields are compared. */
type AuditState = Partial<Pick<AccessUser, "displayName" | "role" | "status" | "scope" | "jobLabel" | "pages" | "canViewCost">>;

export function describeAuditChange(before: unknown, after: unknown, names: { role: NameOf; store: NameOf }): string {
  const state = (value: unknown): AuditState | null => value && typeof value === "object" && "role" in value ? value as AuditState : null;
  const [from, to] = [state(before), state(after)];
  if (!to) return "";
  const data = (value: AuditState) => value.scope === undefined ? "" : dataText(formFromUser({ ...value, email: "", version: 0, updatedAt: "" } as AccessUser), names.store);
  const pages = (value: AuditState) => PAGE_OPTIONS.filter((option) => value.pages?.includes(option.id)).map((option) => option.label).join("、");
  const fields: Array<[string, (value: AuditState) => string]> = [
    ["名称", (value) => value.displayName ?? ""],
    ["角色", (value) => value.role ? names.role(value.role) : ""],
    ["状态", (value) => value.status === "disabled" ? "停用" : "启用"],
    ["数据", data],
    ["岗位", (value) => value.jobLabel ?? ""],
    ["页面", pages],
    ["看成本", (value) => value.canViewCost === undefined ? "" : value.canViewCost ? "是" : "否"],
  ];
  if (!from) {
    return fields.filter(([label]) => label !== "名称" && label !== "状态")
      .map(([label, read]) => [label, read(to)]).filter(([, value]) => value).map(([label, value]) => `${label}：${value}`).join("；");
  }
  const changes = fields.map(([label, read]) => [label, read(from), read(to)])
    .filter(([, old, next]) => old !== next)
    .map(([label, old, next]) => `${label}：${old || "无"} → ${next || "无"}`);
  const unbound = from.scope?.stores?.length && !to.scope?.stores?.length;
  return [...(unbound ? ["解除店铺绑定"] : []), ...changes].join("；");
}

/** An account name for a colleague without a mailbox. */
export function newStaffEmail(taken: ReadonlySet<string>, randomBytes: (length: number) => Uint8Array): string {
  const alphabet = "abcdefghjkmnpqrstuvwxyz23456789";
  for (;;) {
    const name = Array.from(randomBytes(8), (byte) => alphabet[byte % alphabet.length]).join("");
    const email = `staff-${name}@staff.teruisi.local`;
    if (!taken.has(email)) return email;
  }
}
