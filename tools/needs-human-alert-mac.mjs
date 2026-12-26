#!/usr/bin/env node
// Mac transport of the "需要人工处理" private DingTalk alert for the task queue.
// Mirrors the -TaskQueue mode of tools/n8n-manual-action-alert.ps1 (Windows, retired):
// same message tables, same recipient verification, same at-most-once delivery.
// Routing rule: docs/自动化/通用/workflow-dingtalk-notifications.md.
//
//   node tools/needs-human-alert-mac.mjs --payload-base64 <b64>            local preview, sends nothing
//   node tools/needs-human-alert-mac.mjs --payload-base64 <b64> --execute  verify recipient, then send once
//   node tools/needs-human-alert-mac.mjs --check                           verify recipient only, sends nothing
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { appendFile, mkdir, open, rename, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ownerCorp = "佛山市登荣科技有限公司";
const ownerName = "邓伟章";
const botName = "志高助手";

export const taskRules = {
  "jd-self-operated-daily": "京东自营入仓 / 佛山市马思图电器科技有限公司",
  "jd-logistics-daily": "京东物流 / 志高商用设备旗舰店",
  "jd-promotion-equipment-daily": "京东推广 / 志高商用设备旗舰店",
  "jd-promotion-cutmeat-daily": "京东推广 / 志高切肉机旗舰店",
  "jd-market-ranking-daily": "京东市场榜单 / 志高商用洗碗机旗舰店",
  "jd-cs-equipment-daily": "京东客服 / 志高商用设备旗舰店",
  "jd-cs-chudian-daily": "京东客服 / 志高商用厨电旗舰店",
  "jd-cs-dishwasher-daily": "京东客服 / 志高商用洗碗机旗舰店",
  "jd-cs-cutmeat-daily": "京东客服 / 志高切肉机旗舰店",
  "jd-products-equipment-daily": "京东商品 / 志高商用设备旗舰店",
  "jd-products-chudian-daily": "京东商品 / 志高商用厨电旗舰店",
  "jd-products-cutmeat-daily": "京东商品 / 志高切肉机旗舰店",
  "jd-products-dishwasher-daily": "京东商品 / 志高商用洗碗机旗舰店",
  "tmall-yijiu-daily": "天猫每日导入 / 天猫-志高亿玖专卖店",
  "tmall-lili-daily": "天猫每日导入 / 天猫-志高丽力专卖店",
  "tmall-tuofeng-daily": "天猫每日导入 / 天猫-志高拓丰专卖店",
  "tmall-cuizhiwang-daily": "天猫每日导入 / 天猫-志高炊之王专卖店",
  "tmall-masitu-daily": "天猫每日导入 / 天猫-志高马思图专卖店",
  "tmall-yiyong-daily": "天猫每日导入 / 天猫-志高亿用专卖店",
  "jackyun-daily": "吉客云五表",
  "tmall-warehouse-daily": "天猫入仓实时库存",
  // Mac only (tools/autoimport/helper-recovery.ts); the PS1 has no counterpart.
  "autoimport-helper": "自动取数程序（京东、吉客云、入仓）",
};

export const taskHints = {
  warehouse: ["入仓采集或回查未确认", "核对独立浏览器登录、货主、当日快照和导入批次，确认原操作结果后再处理"],
  generic: ["本轮任务已暂停，需要人工核查", "到运行记录查看该任务，核查店铺登录、验证或活动清单，按原恢复入口处理"],
  challenge: ["出现验证码或安全验证，需要人工在页面上通过", "打开该店铺的浏览器，人工完成验证码或安全验证"],
  credential: ["本机加密凭据缺失、损坏或被平台拒绝", "核对并重新录入该店铺的本机凭据，确认平台接受后再恢复"],
  locked: ["登录或操作被平台限流、暂时锁定", "等待平台限制解除，避免反复尝试登录或提交"],
  identity: ["页面店铺或账号身份与计划不符", "核对任务绑定店铺与当前登录身份，使用该店铺对应的浏览器"],
  submitUnknown: ["业务点击或提交结果未决，远端可能已受理", "先核查远端任务与本地活动清单，按原恢复入口处理，禁止直接重复提交"],
  session: ["登录态缺失或已失效，需要人工登录", "打开该店铺的浏览器完成人工登录，确认进入目标店铺页面"],
  loginPending: ["登录状态在限定时间内未能确认", "打开该店铺的浏览器，核查登录页面和控件，完成登录或验证"],
  content: ["已下载文件或汇总内容未通过校验", "核对该店铺本地活动清单与已下载文件，按原恢复入口处理，避免重复下载或提交"],
  source: ["来源数据尚未就绪", "核查来源平台的数据发布时间，确认数据已就绪后再恢复"],
  loginGate: ["店铺登录或身份验证需要人工处理", "打开该店铺的浏览器核查登录和身份验证；遇验证码则完成验证，凭据被拒则重新录入，锁定则等待解除"],
  customerGate: ["登录闸发现验证码、凭据被拒或临时锁定", "打开该店铺的浏览器核查登录闸；完成验证码、重新录入被拒凭据，或等待平台解除锁定"],
  taskLost: ["下载任务已失败、丢失或存在多个候选，无法自动恢复", "核对该店铺下载中心与本地活动清单，按原恢复入口处理，禁止猜测接管或重复建任务"],
  jackyunLoginGate: ["吉客云登录失败、验证码、凭据被拒或锁定、专用浏览器未完成首次登录配置", "打开吉客云专用浏览器登录或完成验证"],
  jackyunImportUnknown: ["原导入结果或规则版本无法确认，需人工核对", "到数据导入页核对导入结果后重新排队"],
  helperStuck: ["取数程序卡住，暂时没能自动恢复（仍会继续尝试），京东、吉客云和入仓任务已停下", "让 AI 检查并重启自动取数程序（5791）", "恢复后，当天没跑的任务会自动接着跑"],
};

export const taskReasons = {
  TMALL_WAREHOUSE_MANUAL_ACTION: "warehouse",
  TERMINAL_MANUAL_ACTION: "generic",
  MANUAL_ACTION_CHALLENGE: "challenge",
  MANUAL_ACTION_CREDENTIAL: "credential",
  MANUAL_ACTION_LOCKED: "locked",
  MANUAL_ACTION_IDENTITY: "identity",
  MANUAL_ACTION_SUBMIT_UNKNOWN: "submitUnknown",
  MANUAL_ACTION_SOURCE_NOT_READY: "source",
  MANUAL_ACTION_SESSION_ABSENT: "session",
  MANUAL_ACTION_LOGIN_PENDING: "loginPending",
  MANUAL_ACTION_CONTENT_INVALID: "content",
  JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION: "challenge",
  JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED: "credential",
  JD_SELF_OPERATED_LOGIN_LOCKED: "locked",
  JD_SELF_OPERATED_LOGIN_SUBMISSION_UNKNOWN: "submitUnknown",
  JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: "loginGate",
  JD_SELF_OPERATED_IDENTITY_MISMATCH: "identity",
  JD_SELF_OPERATED_DOWNLOAD_TASK_UNCLEAR: "taskLost",
  JD_LOGISTICS_LOGIN_CHALLENGE_MANUAL_ACTION: "challenge",
  JD_LOGISTICS_LOGIN_CREDENTIAL_REJECTED_MANUAL_ACTION: "credential",
  JD_LOGISTICS_LOGIN_CREDENTIAL_UNAVAILABLE_MANUAL_ACTION: "credential",
  JD_LOGISTICS_LOGIN_LOCKED_MANUAL_ACTION: "locked",
  JD_LOGISTICS_LOGIN_SUBMISSION_UNKNOWN_MANUAL_ACTION: "submitUnknown",
  JD_LOGISTICS_LOGIN_NOT_COMPLETED_MANUAL_ACTION: "loginPending",
  JD_LOGISTICS_LOGIN_FORM_NOT_READY_MANUAL_ACTION: "loginPending",
  JD_LOGISTICS_LOGIN_CONTROL_AMBIGUOUS: "loginPending",
  JD_LOGISTICS_LOGIN_ORIGIN_REJECTED: "identity",
  JD_LOGISTICS_LOGIN_STORE_MISMATCH: "identity",
  JD_LOGISTICS_LOGIN_REQUIRED: "session",
  JD_PROMOTION_LOGIN_MANUAL_ACTION: "loginGate",
  JD_PROMOTION_DOWNLOAD_TASK_LOST_MANUAL_ACTION: "taskLost",
  JD_PROMOTION_DOWNLOAD_TASK_UNRESOLVED_MANUAL_ACTION: "submitUnknown",
  JD_MARKET_LOGIN_MANUAL_ACTION: "loginGate",
  JD_PRODUCTS_LOGIN_MANUAL_ACTION: "loginGate",
  PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION: "identity",
  STORE_REGISTRY_MISMATCH_MANUAL_ACTION: "identity",
  PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION: "identity",
  JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION: "locked",
  LOGIN_GATE_MANUAL_ACTION: "customerGate",
  MANUAL_ACTION_LOGIN_REQUIRED: "jackyunLoginGate",
  MANUAL_ACTION_IMPORT_RESULT_UNKNOWN: "jackyunImportUnknown",
  AUTOIMPORT_HELPER_SLOT_STUCK: "helperStuck",
};

/** On this Mac a stopped Tmall login opens the store's window by itself (tools/autoimport/tmall-login-assist.ts). */
const signIn = "电脑上会弹出该店铺的窗口，请在里面登录或完成验证";
const continues = "登录成功后约半分钟，窗口自动关闭、任务自动接着跑；推广页（万相台）登录后请按 Cmd+Q 关闭窗口。没有接着跑时，再到 运行记录 点「重新排队」";
const tmallSignIn = {
  MANUAL_ACTION_CHALLENGE: [taskHints.challenge[0], signIn, continues],
  MANUAL_ACTION_LOGIN_PENDING: [taskHints.loginPending[0], signIn, continues],
  MANUAL_ACTION_SESSION_ABSENT: [taskHints.session[0], signIn, continues],
  MANUAL_ACTION_CREDENTIAL: ["平台提示账号或密码不正确", signIn, `${continues}。保存的账号密码需要重新录入，否则下次过期还会停下`],
  TMALL_DAILY_SESSION_LOGIN_WINDOW_OPEN: ["该店铺的浏览器窗口还开着，任务没有开始，正在等你处理完", "请在已经打开的窗口里登录或完成操作",
    "登录成功后窗口自动关闭、任务自动接着跑；窗口没有自动关闭时，处理完请按 Cmd+Q 关闭。没有接着跑时，再到 运行记录 点「重新排队」"],
  TMALL_SESSION_RENEWAL_FAILED: ["今天的数据已导完；提前续登没有成功，当前登录可能在下次任务前过期", signIn, "登录成功后窗口自动关闭，不需要重新排队；45 分钟内没有登录会自动收起，明天再提醒"],
};

const payloadFields = ["ruleKey", "planDate", "logicalRunId", "attemptId", "errorClass"];
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;
const own = (table, key) => Object.hasOwn(table, key) ? table[key] : undefined;

/** Only static table text reaches the message; unknown codes still alert with generic wording. */
export function buildTaskQueueAlert(encodedPayload, now = new Date()) {
  let payload;
  try { payload = JSON.parse(Buffer.from(encodedPayload, "base64").toString("utf8")); } catch { throw new Error("invalid_payload"); }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)
    || Object.keys(payload).length !== payloadFields.length || payloadFields.some(field => typeof payload[field] !== "string")
    || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(payload.ruleKey) || !/^\d{4}-\d{2}-\d{2}$/.test(payload.planDate)
    || !uuid.test(payload.logicalRunId) || !uuid.test(payload.attemptId) || payload.errorClass.length > 512) {
    throw new Error("invalid_payload");
  }
  const label = own(taskRules, payload.ruleKey) ?? "自动导入任务（未登记链路/店铺）";
  const hint = (/^tmall-[a-z]+-daily$/.test(payload.ruleKey) && payload.ruleKey !== "tmall-warehouse-daily" ? own(tmallSignIn, payload.errorClass) : undefined)
    ?? taskHints[own(taskReasons, payload.errorClass) ?? "generic"];
  const key = createHash("sha256")
    .update(`task-queue-v1|${payload.ruleKey}|${payload.planDate}|${payload.logicalRunId}|${payload.attemptId}`).digest("hex");
  const shanghai = new Date(now.getTime() + 8 * 3_600_000).toISOString().slice(0, 19).replace("T", " ");
  const message = ["【运营自动化】需要人工处理", `流程：${label}`, `上海时间：${shanghai}`,
    `原因：${hint[0]}`, `请你处理：${hint[1]}`, `下一步：${hint[2] ?? "处理后到 运行记录 点「重新排队」"}`].join("\n");
  return { key, message };
}

function runDws(args) {
  const bin = process.env.TERUISI_DWS_BIN?.trim()
    || path.join(process.env.TERUISI_MAC_SUPPORT_DIR?.trim() || path.join(os.homedir(), "Library/Application Support/TeruisiMac"), "tools/bin/dws");
  return new Promise((resolve, reject) => {
    execFile(bin, [...args, "--format", "json", "--timeout", "15"], {
      timeout: 25_000, maxBuffer: 4 * 1024 * 1024,
      // dws is a Node script; launchd's PATH has no node.
      env: { ...process.env, PATH: `${path.dirname(process.execPath)}:${process.env.PATH ?? "/usr/bin:/bin"}` },
    }, (error, stdout) => {
      // Never surface stdout/stderr: they can carry identities.
      if (error) return reject(new Error("dws_failed"));
      let body;
      try { body = JSON.parse(stdout); } catch { return reject(new Error("dws_failed")); }
      if (body?.success === false) return reject(new Error("dws_rejected"));
      resolve(body);
    });
  });
}

export async function resolveRecipient(dws = runDws) {
  const profiles = ((await dws(["profile", "list"])).profiles ?? [])
    .filter(item => item.isCurrent === true && item.corpName === ownerCorp && item.userName === ownerName);
  if (profiles.length !== 1) throw new Error("owner_profile_ambiguous");
  const [profile] = profiles;
  const binding = ["--profile", profile.profile];
  const self = (await dws(["contact", "user", "get-self", ...binding])).result;
  if (!Array.isArray(self) || self.length !== 1) throw new Error("owner_ambiguous");
  const employee = self[0].orgEmployeeModel;
  if (!employee?.userId || employee.userId !== profile.userId || employee.corpId !== profile.corpId
    || employee.orgUserName !== ownerName) throw new Error("owner_mismatch");
  const found = ((await dws(["contact", "user", "search", "--query", ownerName, ...binding])).result ?? [])
    .filter(item => item.name === ownerName);
  if (found.length !== 1 || found[0].userId !== employee.userId) throw new Error("owner_search_ambiguous");
  const robots = (await dws(["chat", "bot", "search", "--name", botName, "--page", "1", "--size", "30", ...binding])).robotList ?? [];
  const bots = robots.filter(item => item.robotName === botName);
  if (robots.length >= 30 || bots.length !== 1 || !bots[0].robotCode) throw new Error("bot_ambiguous");
  return { profile: profile.profile, user: employee.userId, bot: bots[0].robotCode };
}

const knownReasons = new Set(["owner_profile_ambiguous", "owner_ambiguous", "owner_mismatch", "owner_search_ambiguous",
  "bot_ambiguous", "dws_rejected", "dws_failed", "delivery_unconfirmed", "invalid_payload"]);
const reasonOf = error => knownReasons.has(error?.message) ? error.message : "notification_unconfirmed";

/** At most one send per attempt: the key file is created exclusively before the only send call,
 * and any existing file (sending/sent/unknown) suppresses a replay. A failed identity check leaves no file. */
export async function deliverAlert(alert, { stateRoot, dws = runDws, now = () => new Date() }) {
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  const statePath = path.join(stateRoot, `${alert.key}.json`);
  const record = (status, reason) => JSON.stringify({ version: 1, key: alert.key, status, ...(reason ? { reason } : {}), at: now().toISOString() });
  let recipient;
  try { recipient = await resolveRecipient(dws); } catch (error) {
    return { status: "identity_failed", reason: reasonOf(error), executed: false };
  }
  let handle;
  try { handle = await open(statePath, "wx", 0o600); } catch (error) {
    if (error?.code === "EEXIST") return { status: "suppressed", executed: false };
    throw error;
  }
  try { await handle.writeFile(record("sending")); await handle.sync(); } finally { await handle.close(); }
  const finish = async (status, reason) => {
    const temporary = `${statePath}.${process.pid}.tmp`;
    await writeFile(temporary, record(status, reason), { mode: 0o600 });
    await rename(temporary, statePath);
  };
  try {
    const sent = await dws(["chat", "+messages-send", "--as", "bot", "--profile", recipient.profile,
      "--robot-code", recipient.bot, "--users", recipient.user, "--text", alert.message, "--yes"]);
    const inner = sent?.result?.result;
    const undelivered = [...(inner?.invalidStaffIdList ?? []), ...(inner?.flowControlledStaffIdList ?? [])].filter(Boolean);
    if (sent?.ok !== true || sent.result?.success !== true || sent.result.errorCode !== 0
      || typeof inner?.processQueryKey !== "string" || !inner.processQueryKey || undelivered.length) throw new Error("delivery_unconfirmed");
  } catch (error) {
    // The message may have left; keep the reservation and never resend.
    await finish("unknown", reasonOf(error)).catch(() => undefined);
    return { status: "unknown", reason: reasonOf(error), executed: true };
  }
  await finish("sent");
  return { status: "sent", executed: true };
}

async function main(argv) {
  const stateRoot = path.join(process.env.TERUISI_MAC_SUPPORT_DIR?.trim()
    || path.join(os.homedir(), "Library/Application Support/TeruisiMac"), "needs-human-alert");
  let result;
  let key = "";
  try {
    if (argv.length === 1 && argv[0] === "--check") {
      await resolveRecipient();
      result = { status: "recipient_verified", executed: false };
    } else {
      const index = argv.indexOf("--payload-base64");
      const alert = buildTaskQueueAlert(index >= 0 ? argv[index + 1] ?? "" : "");
      key = alert.key;
      result = argv.includes("--execute") ? await deliverAlert(alert, { stateRoot }) : { status: "local_preview", executed: false, message: alert.message };
    }
  } catch (error) { result = { status: "not_sent", reason: reasonOf(error), executed: false }; }
  console.log(JSON.stringify(result));
  if (argv.includes("--execute")) {
    // The caller's stderr is discarded by the helper's worker thread, so outcomes are kept here.
    await mkdir(stateRoot, { recursive: true, mode: 0o700 }).catch(() => undefined);
    await appendFile(path.join(stateRoot, "alerts.jsonl"), JSON.stringify({ at: new Date().toISOString(), key, ...result }) + "\n", { mode: 0o600 }).catch(() => undefined);
  }
  return ["sent", "suppressed", "local_preview", "recipient_verified"].includes(result.status) ? 0 : 2;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = await main(process.argv.slice(2));
}
