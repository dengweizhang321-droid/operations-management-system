/** Fixed failure codes of the form `<CHAIN>_<STEP>_<REASON>`.
 *
 * The reason always comes from this table, or from a stable upper-case code our
 * own tools put at the start of a message. Page text, URLs, shop names and
 * account names never reach a code. A code only explains a failure: whether a
 * failure needs a person is decided by each runner before this is consulted.
 * Order matters: the first match wins, specific causes before general ones. */
const reasons: ReadonlyArray<readonly [string, RegExp]> = [
  ["BROWSER_BUSY", /拒绝复用|被并发进程占用|被其他进程占用|端口已占用|端口归属无法确认|需要独占|处于人工操作模式|另一种窗口模式|已有任务正在执行|执行锁|ProcessSingleton/],
  ["BROWSER_CLOSED", /(?:Target|page|context|browser)\b[^\n]{0,40}\bclosed\b|没有可用上下文|Chromium 不可用|Chromium 或 [^\n]{0,60}缺失|connectOverCDP/i],
  ["LOGIN_CREDENTIAL_REJECTED", /凭据/],
  ["LOGIN_LOCKED", /过于频繁|操作受限|访问受限|账号异常/],
  ["PLATFORM_REFUSED", /业务码\s*601|未经京东授权/],
  ["LOGIN_NOT_COMPLETED", /waiting_login|尚未登录|登录态已失效|登录[^\s]{0,12}(?:未完成|无法确认|失效|无效|超时)|必要登录键|登录 Cookie/],
  ["IDENTITY_MISMATCH", /身份.{0,12}(?:不一致|不符)|身份链接应唯一/],
  ["HTTP_5XX", /HTTP\s*5\d\d/i],
  ["HTTP_4XX", /HTTP\s*4\d\d/i],
  ["NETWORK_FAILED", /fetch failed|ECONN|ENOTFOUND|EPIPE|EAI_AGAIN|socket hang up|net::ERR_/],
  ["REQUEST_TIMEOUT", /aborted due to timeout|ETIMEDOUT/],
  ["SOURCE_NOT_READY", /尚未开放|尚未返回可导入数据|没有可导入的商品行|数据仍在加载/],
  ["STAGE_TIMEOUT", /超过 \d+ 分钟未完成/],
  ["DATE_NOT_SELECTED", /日期选择未生效|日期回显|日期面板|日期显示区域|日期确认按钮|时间入口|日历|未进入区间起点|可选单元格/],
  ["DOWNLOAD_TASK_UNCLEAR", /Ambiguous|uniquely|Expected exactly one|任务[^\n]{0,20}(?:不唯一|无法唯一|歧义)|多个[^\n]{0,20}任务|无法唯一定位|任务[^\n]{0,20}尚未唯一/],
  ["DOWNLOAD_TASK_TIMEOUT", /任务[^\n]{0,30}(?:未生成完成|尚未生成完成|未完成|完成超时)/],
  ["DOWNLOAD_TASK_FAILED", /任务[^\n]{0,40}失败/],
  ["IMPORT_FAILED", /导入失败|导入后|导入或校验未完成|批次状态不是|已发布批次/],
  ["DOWNLOAD_FILE_INVALID", /(?:下载文件|下载结果|报表|XLSX?|ZIP|CSV|工作簿)[^\n]{0,40}(?:不存在|为空|不完整|缺少|缺失|不是|超过|不一致|无效|没有|哈希变化)|(?:下载文件|下载)[^\n]{0,10}失败/],
  ["PAGE_TIMEOUT", /Timeout \d+ms exceeded|等待[^\n]{0,30}超时/],
  ["ACTIVE_TASK_LEFTOVER", /清单/],
  ["CONFIG_INVALID", /受控账号不一致|注册表|起始日/],
  ["TIMED_OUT", /超时|timed out|\btimeout\b/i],
  ["PAGE_CHANGED", /不唯一|唯一|未选中|未实际选中|未生效|弹窗|抽屉|页签|按钮|入口/],
];

/** A code our own tools raise: at least two upper-case words, alone or before a colon/space. */
const stableCode = /^([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?=$|[\s:：])/;

export function failureCode(chain: string, step: string, error: unknown): string {
  const message = (error instanceof Error ? error.message : typeof error === "string" ? error : "").trim();
  const own = stableCode.exec(message)?.[1];
  if (own?.startsWith(`${chain}_`)) return own.slice(0, 120);
  // A collector's own code often repeats the step ("JDSZ_RANK_LOCATE_EMPTY" for step RANK_LOCATE);
  // keep only the reason so the final code reads JD_PRODUCTS_RANK_LOCATE_EMPTY.
  const ownReason = own && /^[A-Z0-9_]+$/.test(step)
    ? own.replace(new RegExp(`^(?:JDSZ_|JD_)?${step}_(?=[A-Z0-9])`), "")
    : own;
  const reason = ownReason?.slice(0, 60) ?? reasons.find(([, pattern]) => pattern.test(message))?.[0] ?? "UNCLASSIFIED";
  return `${chain}_${step}_${reason}`.slice(0, 120);
}

/** The terminating error of a child process from the tail of its stderr. The
 * tail can start with progress lines, and ends with stack frames; Playwright
 * errors start with the call (`locator.waitFor: Timeout ...`), not `Error:`. */
export function childFailureMessage(stderr: string | undefined): string {
  const lines = (stderr ?? "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  const frames = lines.filter((line) => /^at /.test(line));
  const messages = lines.filter((line) => !/^at /.test(line));
  const start = /^(?:[A-Za-z]*Error(?:\s*\[[^\]]*\])?|[A-Za-z]+\.[A-Za-z$]+):\s+/;
  const line = messages.findLast((item) => start.test(item)) ?? messages.at(-1) ?? "";
  const message = line.replace(/^[A-Za-z]*Error(?:\s*\[[^\]]*\])?:\s+/, "");
  // A bare timeout says nothing about where; the date picker is the one place worth naming.
  return /Timeout \d+ms exceeded/.test(message) && frames.some((frame) => /^at (?:async )?selectDa(?:y|teRange)\b/.test(frame))
    ? `日期选择未生效：${message}` : message;
}
