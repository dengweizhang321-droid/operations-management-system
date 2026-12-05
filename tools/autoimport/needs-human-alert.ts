import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { sendDingTalkRobotText } from "../../lib/dingtalk/custom-robot";

// Names verified against autoimport_rules.json and the two store registries.
// Keep caller-provided labels/codes out of the text, including unknown values.
export const needsHumanRuleNames: Readonly<Record<string, string>> = Object.freeze({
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
});

const hints = {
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
} as const;

// These codes describe an already-classified needs_human final. They never
// decide task status: ordinary failures (even SOURCE_NOT_READY at 23:00) skip
// the notifier entirely. Some runners deliberately collapse several causes.
export const needsHumanReasonKinds: Readonly<Record<string, keyof typeof hints>> = Object.freeze({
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
});

export type NeedsHumanTask = { ruleKey: string; planDate: string; logicalRunId: string; attemptId: string };
type ReportEvent = { kind: string; outcome?: string; errorClass?: string };
export type NeedsHumanAlertDependencies = {
  stateRoot?: string;
  now?: () => Date;
  send?: (text: string) => Promise<unknown>;
  log?: (message: string) => void;
};

export function needsHumanMessage(task: NeedsHumanTask, errorClass?: string, now = new Date()): string {
  const label = Object.hasOwn(needsHumanRuleNames, task.ruleKey) ? needsHumanRuleNames[task.ruleKey] : "自动导入任务（未登记链路/店铺）";
  const hint = Object.hasOwn(needsHumanReasonKinds, errorClass ?? "") ? hints[needsHumanReasonKinds[errorClass!]] : hints.generic;
  const shanghaiTime = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).format(now);
  return ["【运营自动化】需要人工处理", `流程：${label}`, `上海时间：${shanghaiTime}`,
    `原因：${hint[0]}`, `请你处理：${hint[1]}`, "下一步：处理后到 运行记录 点「重新排队」"].join("\n");
}

/** One durable create-only reservation BEFORE the non-idempotent send. A
 * failed/unknown delivery or a crash keeps the reservation; never auto-retry.
 * needs_human never auto-requeues. An operator requeue keeps logicalRunId but
 * the next claim allocates a new attemptId, allowing one new alert that day.
 * Exclusive creation also deduplicates concurrent helper worker threads. */
export async function notifyNeedsHuman(task: NeedsHumanTask, event: ReportEvent, deps: NeedsHumanAlertDependencies = {}): Promise<void> {
  if (event.kind !== "final" || event.outcome !== "needs_human") return;
  try {
    const stateRoot = deps.stateRoot ?? (process.env.LOCALAPPDATA
      ? path.join(process.env.LOCALAPPDATA, "TERUISI", "autoimport-needs-human-alert") : undefined);
    if (!stateRoot || !path.isAbsolute(stateRoot)) throw new Error("alert_state_root_unavailable");
    const text = needsHumanMessage(task, event.errorClass, deps.now?.());
    const key = createHash("sha256").update(JSON.stringify([task.ruleKey, task.planDate, task.logicalRunId, task.attemptId])).digest("hex");
    await mkdir(stateRoot, { recursive: true });
    try {
      await writeFile(path.join(stateRoot, `${key}.json`), JSON.stringify({ version: 1, key, status: "reserved" }), { flag: "wx", mode: 0o600 });
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "EEXIST") return;
      throw error;
    }
    await (deps.send ?? ((message: string) => sendDingTalkRobotText({
      webhook: process.env.DINGTALK_ROBOT_WEBHOOK ?? "",
      secret: process.env.DINGTALK_ROBOT_SECRET ?? "",
      text: message,
    })))(text);
  } catch {
    // Never log the thrown text: transports can embed webhooks or page data.
    // Even a broken log sink must not change the accepted task final.
    try { (deps.log ?? console.error)("[autoimport] needs_human alert failed; no automatic delivery retry"); } catch { /* best effort */ }
  }
}

/** All six helper report callbacks use this wrapper; runners stay transport
 * agnostic. A rejected/stale backend report cannot trigger an alert. */
export function withNeedsHumanAlert<Event extends ReportEvent>(
  task: NeedsHumanTask, report: (event: Event) => Promise<void>, deps?: NeedsHumanAlertDependencies,
): (event: Event) => Promise<void> {
  return async event => {
    await report(event);
    await notifyNeedsHuman(task, event, deps);
  };
}
