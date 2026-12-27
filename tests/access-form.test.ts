import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  EMPTY_FORM, KEEP_ONE_STORE, actionLabel, buildSubmission, canToggleCost, chooseJob, chooseMode, describeAuditChange,
  formFromUser, needsUnrestrictedConfirm, newStaffEmail, resultText, toggleStore, unbindPayload, warningText,
  type AccessForm, type AccessUser,
} from "@/lib/auth/access-form";
import { NO_COST_JOBS } from "@/lib/auth/page-catalog";

const read = (file: string) => readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
const STORE_A = "jd-maidehao-operator1";
const STORE_B = "jd-chudian-weizhang";
const NONE = { warehouses: [], channels: [], platforms: [] };
const names = (key: string) => key === STORE_A ? "甲店" : "乙店";

const account = (changes: Partial<AccessUser>): AccessUser => ({
  email: "clerk@example.test", displayName: "店员", role: "viewer", status: "active", scope: { ...NONE },
  version: 3, updatedAt: "2026-12-26T00:00:00Z", ...changes,
});
const manager = () => account({ scope: { ...NONE, stores: [STORE_A] }, jobLabel: "店长", pages: ["store-panorama", "cs-manager"], canViewCost: true });
const filled = (changes: Partial<AccessForm>): AccessForm => ({ ...EMPTY_FORM, email: "Clerk@Example.test ", displayName: "店员", reason: "开账号", ...changes });

function payload(form: AccessForm, saved: AccessUser | null) {
  const result = buildSubmission(form, saved);
  assert.ok("payload" in result, "problem" in result ? result.problem : "");
  return result.payload;
}

// The server test replays these, so what the page sends and what the server accepts cannot drift apart.
function samplePayloads() {
  let shop = filled({});
  shop = chooseJob(shop, "店长");
  shop = toggleStore(shop, STORE_A, true);
  return {
    createNothingChosen: payload(filled({}), null),
    createShopManager: payload({ ...shop, email: "manager@example.test" }, null),
    switchToService: payload({ ...chooseJob(formFromUser(manager()), "客服"), reason: "换岗" }, manager()),
    disable: payload({ ...formFromUser(manager()), status: "disabled", reason: "停用" }, manager()),
    unbind: unbindPayload(manager(), " 离岗 "),
  };
}

test("page payloads are the ones the server test replays", () => {
  // The server refuses a request that leaves the range out: null has to be said.
  for (const [name, sent] of Object.entries(samplePayloads())) assert.ok("scope" in sent, name);
  assert.deepEqual(JSON.parse(JSON.stringify(samplePayloads())), JSON.parse(read("tests/fixtures/access-form-payloads.json")));
});

test("a new account saved without choosing anything can see nothing", () => {
  const sent = payload(filled({}), null);
  assert.deepEqual(sent, { email: "clerk@example.test", displayName: "店员", role: "viewer", status: "active", scope: NONE, reason: "开账号" });
  assert.equal(resultText(filled({}), names), "还没分配店铺，什么都看不到。");
});

test("saving an existing account without changes keeps its role, range and status", () => {
  const existing = [
    account({ role: "admin", scope: null }),
    account({ role: "viewer", scope: { ...NONE, platforms: ["京东"] } }),
    account({ role: "analyst", scope: { ...NONE, channels: ["渠道甲"], warehouses: ["仓库甲"] } }),
    account({ role: "operator", scope: null, status: "disabled" }),
    account({ role: "analyst", scope: { ...NONE } }),
    account({ role: "viewer", scope: { ...NONE } }),
    manager(),
  ];
  for (const user of existing) {
    const form = { ...formFromUser(user), reason: "不改" };
    const sent = payload(form, user);
    assert.deepEqual([sent.role, sent.status, sent.scope], [user.role, user.status, user.scope]);
    assert.equal(sent.expectedVersion, user.version);
    assert.equal("canViewCost" in sent, Boolean(user.scope?.stores));
    assert.equal(needsUnrestrictedConfirm(form, user), false);
  }
});

test("a bound account cannot be widened or emptied by saving", () => {
  const saved = manager();
  for (const mode of ["all", "scope"] as const) {
    assert.ok("problem" in buildSubmission({ ...chooseMode(formFromUser(saved), mode), reason: "改" }, saved));
  }
  const emptied = toggleStore(formFromUser(saved), STORE_A, false);
  assert.deepEqual(buildSubmission(emptied, saved), { problem: KEEP_ONE_STORE });
  const moved = toggleStore(toggleStore(formFromUser(saved), STORE_B, true), STORE_A, false);
  assert.deepEqual((payload({ ...moved, reason: "换店" }, saved).scope as { stores: string[] }).stores, [STORE_B]);
});

test("unbinding sends the saved account, disabled, without any store grant", () => {
  assert.deepEqual(unbindPayload(manager(), " 离岗 "), {
    displayName: "店员", role: "viewer", status: "disabled", scope: NONE, unbindStores: true, expectedVersion: 3, reason: "离岗",
  });
});

test("promotion and customer service never get cost from the page", () => {
  for (const job of NO_COST_JOBS) {
    const chosen = chooseJob(toggleStore(filled({}), STORE_A, true), job);
    assert.equal(chosen.cost, false);
    assert.equal(canToggleCost(chosen), false);
    const switched = chooseJob(formFromUser(manager()), job);
    assert.equal(payload({ ...switched, reason: "换岗" }, manager()).canViewCost, false);
  }
  assert.equal(canToggleCost(chooseJob(toggleStore(filled({}), STORE_A, true), "店长")), true);
  const python = read("backend/access_control/page_catalog.py");
  assert.match(python, new RegExp(`NO_COST_JOBS = \\(${NO_COST_JOBS.map((job) => `"${job}"`).join(", ")}\\)`));
});

test("choosing stores only forces the viewer role, and widening to all asks first", () => {
  assert.equal(payload(chooseMode(filled({ role: "admin", mode: "all" }), "store"), null).role, "viewer");
  assert.equal(needsUnrestrictedConfirm(filled({ mode: "all" }), null), true);
  assert.equal(needsUnrestrictedConfirm(filled({ mode: "all" }), account({ scope: { ...NONE, platforms: ["京东"] } })), true);
  assert.equal(needsUnrestrictedConfirm(filled({ mode: "all" }), account({ scope: null })), false);
});

test("the result sentence and warnings describe what will be saved", () => {
  const form = formFromUser(manager());
  assert.equal(resultText(form, names), "只看 甲店；能打开店铺分析、客服管家；能看成本和毛利；不能修改任何数据。（要等钉钉登录和这些页面上线后才能用）");
  assert.match(resultText({ ...form, status: "disabled" }, names), /账号停用.*改回启用就恢复/);
  assert.equal(warningText({ ...form, pages: [] }, manager()), "还没选页面，保存后这个账号什么都打不开。");
  assert.match(warningText(filled({ mode: "all", role: "viewer" }), null), /能看全部店铺/);
});

test("the audit list says in Chinese what changed", () => {
  const look = { role: (code: string) => code === "viewer" ? "查看者" : code, store: names };
  const state = (user: AccessUser) => ({ ...user, email: undefined, version: undefined });
  assert.equal(describeAuditChange(state(manager()), state({ ...manager(), canViewCost: false, status: "disabled" }), look), "状态：启用 → 停用；看成本：是 → 否");
  const unbound = describeAuditChange(state(manager()), state(account({ status: "disabled" })), look);
  assert.match(unbound, /^解除店铺绑定；状态：启用 → 停用；数据：只看 甲店 → 还没分配店铺/);
  assert.equal(describeAuditChange(null, state(account({ scope: null, role: "viewer" })), look), "角色：查看者；数据：全部数据");
  assert.equal(describeAuditChange(null, { sourceCounts: {} }, look), "");
  assert.equal(actionLabel("user_created"), "新建账号");
  assert.equal(actionLabel("something_new"), "something_new");
});

test("a generated account name is new and has no real mailbox", () => {
  let call = 0;
  const bytes = (length: number) => new Uint8Array(length).fill(call++);
  const first = newStaffEmail(new Set(), bytes);
  assert.match(first, /^staff-[a-z2-9]{8}@staff\.teruisi\.local$/);
  call = 0;
  assert.notEqual(newStaffEmail(new Set([first]), bytes), first);
});

test("looking at stores only and going back changes neither role nor range", () => {
  const ranges = [null, { ...NONE, platforms: ["京东"], channels: ["渠道甲"] }];
  for (const role of ["admin", "operator", "analyst"]) {
    for (const scope of ranges) {
      const user = account({ role, scope });
      const opened = formFromUser(user);
      const looked = chooseMode(opened, "store");
      assert.equal(payload({ ...looked, reason: "看一眼" }, user).role, "viewer");
      const back = chooseMode(looked, opened.mode);
      const sent = payload({ ...back, displayName: "改名", reason: "只改名" }, user);
      assert.deepEqual([sent.role, sent.scope], [role, scope], `${role} ${opened.mode}`);
    }
  }
  assert.match(read("app/access-control/user-form.tsx"), /value=\{store \? "viewer" : form\.role\}/);
});

test("names containing a comma or a line break are not split unless that field is edited", () => {
  const scope = { warehouses: ["仓库一\n二号库"], channels: ["切肉机，旗舰店"], platforms: ["京东", "a,b"] };
  const user = account({ role: "analyst", scope });
  const form = { ...formFromUser(user), reason: "不改" };
  assert.deepEqual(payload(form, user).scope, scope);
  assert.match(resultText(form, names), /渠道 切肉机，旗舰店/);
  const edited = payload({ ...form, platforms: "天猫，拼多多" }, user).scope;
  assert.deepEqual(edited, { ...scope, platforms: ["天猫", "拼多多"] });
});

test("swapping a shop manager's store keeps the cost choice either way round", () => {
  for (const cost of [true, false]) {
    const saved = { ...manager(), canViewCost: cost };
    const removeFirst = toggleStore(toggleStore(formFromUser(saved), STORE_A, false), STORE_B, true);
    const addFirst = toggleStore(toggleStore(formFromUser(saved), STORE_B, true), STORE_A, false);
    for (const form of [removeFirst, addFirst]) assert.equal(payload({ ...form, reason: "换店" }, saved).canViewCost, cost);
  }
  // A job picked before any store still gets its usual setting once one is ticked.
  assert.equal(toggleStore(chooseJob(filled({}), "店长"), STORE_A, true).cost, true);
  assert.match(read("app/access-control/user-form.tsx"), /aria-checked=\{form\.cost && hasStore\}/);
});

test("5-1B-6: adding or swapping a store on an already-bound account never auto-opens pages or cost", () => {
  // Bound shop manager with cleared pages and cost off.
  const clearedManager = { ...manager(), pages: [], canViewCost: false };
  const added = toggleStore(formFromUser(clearedManager), STORE_B, true);
  assert.deepEqual(added.stores, [STORE_A, STORE_B]);
  assert.deepEqual(added.pages, []);
  assert.equal(added.cost, false);

  // Removing all stores then ticking another on an already-bound account still leaves pages/cost alone.
  const swapped = toggleStore(toggleStore(formFromUser(clearedManager), STORE_A, false), STORE_B, true);
  assert.deepEqual(swapped.stores, [STORE_B]);
  assert.deepEqual(swapped.pages, []);
  assert.equal(swapped.cost, false);

  // Unticking one of two stores never triggers preset even when pages are empty.
  const twoStores = { ...clearedManager, scope: { ...NONE, stores: [STORE_A, STORE_B] } };
  const narrowed = toggleStore(formFromUser(twoStores), STORE_B, false);
  assert.deepEqual(narrowed.stores, [STORE_A]);
  assert.deepEqual(narrowed.pages, []);
  assert.equal(narrowed.cost, false);

  // An account opened with no bound stores DOES apply preset on ticking the first store.
  const unbound = account({ scope: { ...NONE }, jobLabel: "店长", pages: [], canViewCost: false });
  const firstBound = toggleStore(formFromUser(unbound), STORE_A, true);
  assert.deepEqual(firstBound.pages, ["store-panorama", "cs-manager"]);
  assert.equal(firstBound.cost, true);
});
