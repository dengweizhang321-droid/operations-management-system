import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { buildTaskQueueAlert, deliverAlert, resolveRecipient, taskHints, taskReasons, taskRules } from "../tools/needs-human-alert-mac.mjs";

const payload = { ruleKey: "tmall-yijiu-daily", planDate: "2026-12-12", logicalRunId: "11111111-1111-4111-8111-111111111111",
  attemptId: "22222222-2222-4222-8222-222222222222", errorClass: "MANUAL_ACTION_CHALLENGE" };
const encode = (value: unknown) => Buffer.from(JSON.stringify(value), "utf8").toString("base64");

function fakeDws(overrides: { profiles?: unknown[]; bots?: unknown[]; send?: () => unknown } = {}) {
  const calls: string[][] = [];
  const dws = async (args: string[]) => {
    calls.push(args);
    const command = args.slice(0, 3).join(" ");
    if (command.startsWith("profile list")) return { profiles: overrides.profiles ?? [{ isCurrent: true, corpName: "佛山市登荣科技有限公司", userName: "邓伟章", profile: "corp:user", corpId: "corp", userId: "user" }] };
    if (command === "contact user get-self") return { result: [{ orgEmployeeModel: { userId: "user", corpId: "corp", orgUserName: "邓伟章" } }] };
    if (command === "contact user search") return { result: [{ name: "邓伟章", userId: "user" }] };
    if (command === "chat bot search") return { robotList: overrides.bots ?? [{ robotName: "志高助手", robotCode: "bot" }] };
    if (command.startsWith("chat +messages-send")) return overrides.send ? overrides.send() : { ok: true, result: { success: true, errorCode: 0, result: { processQueryKey: "key" } } };
    throw new Error("unexpected dws call");
  };
  return { calls, dws, sends: () => calls.filter(args => args[1] === "+messages-send") };
}
async function withState(run: (stateRoot: string) => Promise<void>) {
  const stateRoot = await mkdtemp(path.join(os.tmpdir(), "needs-human-"));
  try { await run(stateRoot); } finally { await rm(stateRoot, { recursive: true, force: true }); }
}

test("message carries only fixed text; unknown codes fall back to generic wording; bad payloads are rejected", () => {
  const { message } = buildTaskQueueAlert(encode(payload), new Date("2026-12-12T03:00:00Z"));
  assert.equal(message.split("\n")[1], "流程：天猫每日导入 / 天猫-志高亿玖专卖店");
  assert.equal(message.split("\n")[2], "上海时间：2026-12-12 11:00:00");
  assert.match(message, /验证码/);
  const unknown = buildTaskQueueAlert(encode({ ...payload, errorClass: "PRIVATE detail" })).message;
  assert.ok(unknown.includes(taskHints.generic[0]!) && !unknown.includes("PRIVATE"));
  for (const bad of [{ ...payload, extra: "x" }, { ...payload, attemptId: "x" }, [], null]) assert.throws(() => buildTaskQueueAlert(encode(bad)), /invalid_payload/);
});

test("tables stay identical to the PS1 source they were ported from", async () => {
  const ps1 = await readFile(new URL("../tools/n8n-manual-action-alert.ps1", import.meta.url), "utf8");
  const block = (name: string) => ps1.slice(ps1.indexOf(`$${name}=@{`), ps1.indexOf("\n  }", ps1.indexOf(`$${name}=@{`)));
  const pairs = (name: string) => Object.fromEntries([...block(name).matchAll(/'([^']+)'='([^']+)'/g)].map(match => [match[1], match[2]]));
  // The stuck-helper alert exists only on the Mac.
  const ported = (table: Record<string, unknown>, macOnly: string) => Object.fromEntries(Object.entries(table).filter(([key]) => key !== macOnly));
  assert.deepEqual(ported(taskRules, "autoimport-helper"), pairs("taskRules"));
  assert.deepEqual(ported(taskReasons, "AUTOIMPORT_HELPER_SLOT_STUCK"), pairs("taskReasons"));
  assert.deepEqual(ported(taskHints, "helperStuck"), Object.fromEntries([...block("taskHints").matchAll(/'([^']+)'=@\('([^']+)','([^']+)'\)/g)].map(match => [match[1], [match[2], match[3]]])));
});

test("the stuck-helper alert names the program and what to do", () => {
  const { message } = buildTaskQueueAlert(encode({ ...payload, ruleKey: "autoimport-helper", errorClass: "AUTOIMPORT_HELPER_SLOT_STUCK" }),
    new Date("2026-12-12T03:00:00Z"));
  assert.deepEqual(message.split("\n"), ["【运营自动化】需要人工处理", "流程：自动取数程序（京东、吉客云、入仓）", "上海时间：2026-12-12 11:00:00",
    "原因：取数程序卡住，暂时没能自动恢复（仍会继续尝试），京东、吉客云和入仓任务已停下", "请你处理：让 AI 检查并重启自动取数程序（5791）", "下一步：恢复后，当天没跑的任务会自动接着跑"]);
});

test("sends once as the bot to the verified owner; a replay of the same attempt is suppressed", async () => withState(async stateRoot => {
  const fake = fakeDws();
  const alert = buildTaskQueueAlert(encode(payload));
  assert.equal((await deliverAlert(alert, { stateRoot, dws: fake.dws })).status, "sent");
  assert.equal((await deliverAlert(alert, { stateRoot, dws: fake.dws })).status, "suppressed");
  assert.equal(fake.sends().length, 1);
  const args = fake.sends()[0]!;
  assert.deepEqual([args[args.indexOf("--as") + 1], args[args.indexOf("--users") + 1], args.includes("--group")], ["bot", "user", false]);
}));

test("an unverified recipient never sends and may be tried again; an unconfirmed send is never repeated", async () => withState(async stateRoot => {
  const alert = buildTaskQueueAlert(encode(payload));
  for (const overrides of [{ profiles: [] }, { bots: [] }, { bots: [{ robotName: "志高助手", robotCode: "a" }, { robotName: "志高助手", robotCode: "b" }] }]) {
    const fake = fakeDws(overrides);
    await assert.rejects(resolveRecipient(fake.dws));
    assert.equal((await deliverAlert(alert, { stateRoot, dws: fake.dws })).status, "identity_failed");
    assert.equal(fake.sends().length, 0);
  }
  assert.deepEqual(await readdir(stateRoot), []);
  const lost = fakeDws({ send: () => { throw new Error("dws_failed"); } });
  assert.equal((await deliverAlert(alert, { stateRoot, dws: lost.dws })).status, "unknown");
  assert.equal((await deliverAlert(alert, { stateRoot, dws: lost.dws })).status, "suppressed");
  assert.equal(lost.sends().length, 1);
}));
