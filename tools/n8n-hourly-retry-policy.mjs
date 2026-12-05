import { createHash } from "node:crypto";

export const hourlyRetryErrorWorkflowId = "TeruisiHourlyRetry2026";
export const hourlyRetryDelayMinutes = 60;
// Same workflow + same normalized failure fingerprint failing this many times in
// a row stops hourly retry. Jackyun keeps its own retry budget and is exempt.
// 4, not 3: JdN8nSilentCopy2026 self-healed on 11-15 after 3 identical failures
// (11519/11532/11548, success at 11560); 4 has zero false stops in existing history.
export const hourlyRetrySameFailureStopThreshold = 4;
export const hourlyRetrySameFailureExemptWorkflowIds = ["J8kY2mQ5vR7sT4pN"];
export const hourlyRetryTriggerName = "失败后每小时安全重试入口";

export const hourlyRetryTargets = [
  { workflowId: "J8kY2mQ5vR7sT4pN", fileName: "jackyun-five-dataset-api.workflow.json" },
  { workflowId: "JdN8nSilentCopy2026", fileName: "jd-multi-store-daily.chromium-silent-copy.workflow.json" },
  { workflowId: "JdMarketSilentCopy2026", fileName: "jd-market-ranking-daily.chromium-silent-copy.workflow.json" },
  { workflowId: "JdPromotionDaily2026", fileName: "jd-promotion-daily.workflow.json" },
  { workflowId: "JdPromotionCutMeat2026", fileName: "jd-promotion-cut-meat-20260813-14.workflow.json" },
  { workflowId: "M4xY8kQ2vR6sT9pC", fileName: "tmall-yijiu-direct-pm-candidate.workflow.json" },
  { workflowId: "TmallLiliDaily2026", fileName: "tmall-lili-sycm-cookie-daily.workflow.json" },
  { workflowId: "TmallTuofengDaily2026", fileName: "tmall-tuofeng-sycm-cookie-daily.workflow.json" },
  { workflowId: "TmallCuizhiwangDaily2026", fileName: "tmall-cuizhiwang-sycm-cookie-daily.workflow.json" },
  { workflowId: "TmallMasituDaily2026", fileName: "tmall-masitu-sycm-cookie-daily.workflow.json" },
  { workflowId: "TmallYiyongDaily2026", fileName: "tmall-yiyong-direct-pm-candidate.workflow.json" },
  { workflowId: "JdLogisticsDaily2026", fileName: "jd-logistics-daily.workflow.json" },
];

// Exported (反审 2026-12 tmall-daily-task-queue-20261205 批次 2 第 2 轮) so a
// non-n8n caller (tools/autoimport/tmall-daily-runner.ts) can reuse the exact
// same reviewed needs_human-vs-ordinary boolean test this file's own
// classifyHourlyRetryFailure already applies, without copying the regex
// text into a second, driftable list. Every regex source string here is
// matched with the "iu" flags, exactly as classifyHourlyRetryFailure does
// below -- a caller must not change that. terminalAlertReason (below) is the
// separate, non-boolean "given this is already terminal, which reason code"
// function; it must never be used to decide retry vs not (it returns a
// fallback code, "terminal_manual_action", for literally any unmatched
// text, so treating its return value as "needs_human" would misclassify
// every ordinary retryable failure too).
export const terminalFailurePatterns = [
  "JACKYUN_OSS_DOWNLOAD_|JACKYUN_API_RESUME_MANUAL_ACTION|JACKYUN_BOUND_DOWNLOAD_RESUME_REQUIRED",
  "maintenance_requires_plan_anchor|execution_plan_anchor_changed|coordination_wait_expired|manual_action|maintenance_wait",
  "challenge_present|waiting_login",
  "captcha|验证码|滑块|短信验证|安全验证|security verification|risk control|风控|\\b601\\b",
  "credential|credentials|凭据|dpapi|密码.*(?:缺失|损坏|错误)|授权失效|unauthori[sz]ed|authentication failed|http 40[13]",
  "JACKYUN_PREFLIGHT_RETRY_READY",
  "API_LOGIN_PAGE_NOT_UNIQUE|原运行 n8n-export-first-[1-9]\\d{0,19} 尚未闭合",
  "店铺身份|账号身份|identity(?: mismatch| invalid)|cross[- ]store|跨店|wrong store",
  // 登录态加载超时是风控/掉登录的前兆，不是网络抖动：11-04 两店这一条
  // 之后一小时就转为 waiting_login，重试只是把人工介入推迟一轮。
  // 必须作为精确字面量，不能挂进后面那组 `登录.*(?:…)`：failureText 是把 error
  // 各字段拼接而成，`.*` 会跨字段匹配——节点名 `B·共用登录态：顺序导出五表`
  // 加上无关的 `…状态加载超时` 就会被误判终局。
  // `登录` 与尾巴之间用 [^\s] 且限长 12：failureText 由各字段 join(" ") 拼成，
  // 禁止空白即禁止跨字段，`.*` 会让节点名 `B·共用登录态：顺序导出五表` 配上无关的
  // `下载失败（网络）` 被误判终局。仓库内 8 条真实文案的最大间隔为 10 且均不含空白。
  "登录失效|需要登录|登录状态加载超时|登录[^\\s]{0,12}?(?:失败|异常|拒绝|未就绪)|login (?:required|failed|failure)|not authenticated|session invalid|cookie invalid|passport\\.jd\\.com|login\\.taobao\\.com",
  "多个候选|候选.*不唯一|任务.*歧义|ambiguous|multiple candidates",
  // 响应未决/点击未决与「结果未决」同类：远端可能已受理建任务或导出提交，
  // 自动重发会重复提交。禁止重提类文案一并收口，不要放宽成裸「未决」。
  "点击结果未决|提交结果未决|响应未决|点击未决|禁止自动重提|禁止重新创建任务|禁止重复创建|result unknown|dispatch unknown|click unknown",
  "export_submitting|report_submitting|page_export_submitting|task_click_invoked",
  // 清单已置 submitting 并点过「开始生成」后才抛，远端可能已在生成：
  // 重试会重复建任务（jd-promotion-export.ts:384）。按稳定的「禁止重建」记号匹配，
  // 不要去对那句长文案：原先的 `在 \d+ 秒内` 写法对空格和全角都敏感，
  // 超时常量一改或文案微调就会静默失效。
  "禁止重建|下载中心在\\s*\\d+\\s*秒内未出现本轮唯一任务",
  "source[_ -]?not[_ -]?ready|来源数据未就绪|数据源未就绪|日期.*disabled",
  "活动清单.*无法证明|manifest.*(?:mismatch|ambiguous|invalid)|owner.*conflict|owner.*冲突",
  "唯一商品数.*出售中总数|内容完整性错误|content completeness|内容校验失败|validation failed|日期覆盖.*(?:缺失|不一致)|date coverage.*(?:missing|mismatch)|空文件|零行业务|malformed workbook|批次.*(?:不匹配|回查失败)",
  "逐页货品文件合计 \\d+ 个唯一商品，与出售中总数 \\d+ 不一致|市场榜单导入响应与签收文件、身份、日期或行数不一致",
  // 天猫直连 P/M：已落盘文件或汇总结果的确定性内容校验失败。活动清单停在
  // downloading 时，每次重试只会重新校验同一份本地文件，结论必然相同；而每次重试
  // 又要重新登录千牛/阿里妈妈，白白增加触发验证码的风险，且可重试失败不发钉钉，
  // 问题会连续数日无人知晓。必须终局并转人工。
  // 只收录这些稳定的字面片段，不要写成宽泛的「不一致」「拒绝」：那会把瞬态失败也
  // 一并终局。各片段对应：
  //   计划维度包含非商品主体 / 缺少有效商品 ID —— normalized-import.ts prepareTmallPromotionRows（丽力）
  //   商品 ID 集合与提交批次不一致 —— tmall-direct-product-master-export.ts 分批文件回读（拓丰）
  //   与活动清单证据(数量)不一致 —— 直连 P/M 与逐页货品恢复时，本地文件 sha256/行数与清单不符
  "天猫商品报表计划维度包含非商品主体|天猫商品报表缺少有效商品\\s*ID|商品\\s*ID\\s*集合与提交批次不一致|与活动清单证据(?:数量)?不一致",
  "需要人工|转人工|manual action|required human",
  "京东物流流程未完成；原计划与未决任务已保留，禁止自动重发导出或导入",
  "文件校验未通过",
  "导入未全部完成或覆盖回查未命中",
  "\\bAPI_SERVER_CLOCK_UNVERIFIED\\b",
  "\\bhttp\\s+(?:400|413|415|422)\\b",
];

const boundDownloadFailurePattern = "^JACKYUN_BOUND_DOWNLOAD_RESUME_REQUIRED code=(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|UND_ERR_CONNECT_TIMEOUT|UND_ERR_HEADERS_TIMEOUT|UND_ERR_BODY_TIMEOUT|UND_ERR_SOCKET|HTTP_408|HTTP_429|HTTP_500|HTTP_502|HTTP_503|HTTP_504) attempts=[1-3]$";

function stableUuid(seed) {
  const bytes = Buffer.from(createHash("sha256").update(seed).digest("hex").slice(0, 32), "hex");
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = bytes.toString("hex");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function hourlyRetryWebhookPath(workflowId) {
  const suffix = createHash("sha256").update(`teruisi-hourly-retry:${workflowId}`).digest("hex").slice(0, 40);
  return `teruisi-hourly-retry-${suffix}`;
}

function collectFailureText(value, output = []) {
  if (typeof value === "string") output.push(value);
  else if (Array.isArray(value)) for (const item of value) collectFailureText(item, output);
  else if (value && typeof value === "object") for (const item of Object.values(value)) collectFailureText(item, output);
  return output.join(" ").slice(0, 32_768);
}

/**
 * Pick the alert wording for a terminal failure. Every branch below is already
 * terminal; this only decides which sentence the operator reads, and never
 * whether a retry happens.
 *
 * Order matters: the first match wins, so the causes a human must act on are
 * tested before the generic ones. `manual_action_login_pending` deliberately
 * sits last among the login group — a bounded-wait timeout is the one case that
 * usually clears itself, and claiming it needs a scan would be the same false
 * alarm this change exists to remove.
 *
 * As in `terminalFailurePatterns`, patterns must not span fields: `failureText`
 * is a `join(" ")` of error fields and the node name, so a `.*` would let an
 * unrelated field supply the tail. Forbid whitespace instead of bounding length.
 */
export const terminalAlertReasons = [
  // A fixed token the customer-service helper now returns alongside the
  // collapsed code. Matched first and anchored to the field name so it beats
  // the text heuristics below, which cannot see past that collapsing.
  // `\\\\?"` because the helper body reaches n8n as an escaped JSON string
  // inside the error text (`500 - "{\\"failureReason\\":\\"…\\"}"`), so the
  // quotes may or may not carry a backslash. Verified against exec 11229.
  ["manual_action_challenge", 'failureReason\\\\?":\\\\?"challenge_present'],
  ["manual_action_credential", 'failureReason\\\\?":\\\\?"credential_rejected'],
  ["manual_action_locked", 'failureReason\\\\?":\\\\?"temporarily_locked'],
  ["manual_action_session_absent", 'failureReason\\\\?":\\\\?"session_absent'],
  ["manual_action_login_pending", 'failureReason\\\\?":\\\\?"(?:surface_pending|post_submit_unconfirmed)'],
  // Captcha, slider, SMS or any security check: a human must clear it on screen.
  ["manual_action_challenge", "captcha|验证码|滑块|短信验证|安全验证|security verification|challenge[_ ]present"],
  // Credential missing, corrupt or refused: re-enter it, no amount of scanning helps.
  ["manual_action_credential", "credential[_ ]rejected|凭据(?:缺失|损坏|被拒|未被平台接受)|dpapi|密码[^\\s]{0,6}?(?:缺失|损坏|错误)|授权失效|unauthori[sz]ed|authentication failed"],
  // Rate limited or temporarily locked: waiting is the remedy, not re-login.
  ["manual_action_locked", "风控|操作受限|过于频繁|temporarily[_ ]locked|rate limit|risk control|\\b601\\b"],
  // Wrong shop on screen: never retried on another profile by design.
  ["manual_action_identity", "店铺身份|账号身份|identity(?: mismatch| invalid)|cross[- ]store|跨店|wrong store"],
  // Remote may already have accepted the submit; re-sending could duplicate data.
  ["manual_action_submit_unknown", "点击结果未决|提交结果未决|响应未决|点击未决|禁止自动重提|禁止重新创建任务|禁止重复创建|禁止重建|result unknown|dispatch unknown|click unknown|export_submitting|report_submitting|page_export_submitting|task_click_invoked"],
  // Upstream data for the target day is not published yet: nothing to fix locally.
  ["manual_action_source_not_ready", "source[_ -]?not[_ -]?ready|来源数据未就绪|数据源未就绪"],
  // Session genuinely absent or expired, with no challenge reported.
  ["manual_action_session_absent", "session[_ ]absent|尚未登录|登录失效|需要登录|not authenticated|session invalid|cookie invalid|passport\\.jd\\.com|login\\.taobao\\.com"],
  // Bounded wait elapsed without a verdict. Historically self-clearing.
  ["manual_action_login_pending", "登录状态加载超时|登录状态在有界等待后仍无法确认|login[_ ]pending|waiting_login|登录[^\\s]{0,12}?(?:失败|异常|拒绝|未就绪)"],
  // Downloaded file or its summary failed a deterministic content check: the
  // same file will fail the same way, so the fix is to inspect the file, not to
  // log in again. Last on purpose, so any more actionable cause above wins.
  ["manual_action_content_invalid", "计划维度包含非商品主体|缺少有效商品\\s*ID|商品\\s*ID\\s*集合与提交批次不一致|与活动清单证据(?:数量)?不一致|内容完整性错误|逐页货品文件合计 \\d+ 个唯一商品|市场榜单导入响应与签收文件、身份、日期或行数不一致"],
];

export function terminalAlertReason(failureText) {
  const text = String(failureText ?? "");
  for (const [code, source] of terminalAlertReasons) {
    if (new RegExp(source, "iu").test(text)) return code;
  }
  return "terminal_manual_action";
}

export function classifyHourlyRetryFailure(payload) {
  const workflowId = String(payload?.workflow?.id ?? "");
  if (!hourlyRetryTargets.some((target) => target.workflowId === workflowId)) {
    return { retry: false, reason: "workflow_not_allowed" };
  }
  const mode = String(payload?.execution?.mode ?? payload?.trigger?.mode ?? "");
  if (!new Set(["trigger", "webhook"]).has(mode)) return { retry: false, reason: "execution_mode_not_automatic" };
  const failureText = collectFailureText({
    error: payload?.execution?.error ?? payload?.trigger?.error,
    lastNodeExecuted: payload?.execution?.lastNodeExecuted,
  });
  const verifiedJackyunPreflight = workflowId === "J8kY2mQ5vR7sT4pN"
    && String(payload?.execution?.lastNodeExecuted ?? "") === "B·接口校验与五表下载"
    && String(payload?.execution?.error?.description ?? "") === "JACKYUN_PREFLIGHT_RETRY_READY"
    && !terminalFailurePatterns.some((source) => new RegExp(source, "iu").test(failureText.replaceAll("JACKYUN_PREFLIGHT_RETRY_READY", "")));
  if (verifiedJackyunPreflight) {
    return { retry: true, reason: "verified_preflight_retry", workflowId,
      retryUrl: `http://127.0.0.1:5678/webhook/${hourlyRetryWebhookPath(workflowId)}` };
  }
  const downloadDescription = String(payload?.execution?.error?.description ?? "");
  const jackyunDownloadNode = workflowId === "J8kY2mQ5vR7sT4pN" && payload?.execution?.lastNodeExecuted === "B·接口校验与五表下载";
  if (jackyunDownloadNode && new RegExp(boundDownloadFailurePattern).test(downloadDescription)
    && !terminalFailurePatterns.some(source => new RegExp(source, "iu").test(failureText.replaceAll(downloadDescription, "")))) {
    return { retry: true, reason: "bound_download_resume_required", workflowId,
      retryUrl: `http://127.0.0.1:5678/webhook/${hourlyRetryWebhookPath(workflowId)}` };
  }
  if (jackyunDownloadNode && /fetch failed/iu.test(failureText)) return { retry: false, reason: "download_stage_unverified" };
  if (terminalFailurePatterns.some((source) => new RegExp(source, "iu").test(failureText))) {
    return { retry: false, reason: "manual_intervention_required" };
  }
  return {
    retry: true,
    reason: "retryable_failure",
    workflowId,
    retryUrl: `http://127.0.0.1:5678/webhook/${hourlyRetryWebhookPath(workflowId)}`,
  };
}

function edge(node) {
  return { node, type: "main", index: 0 };
}

export function attachHourlyRetryTarget(workflow, { entryNodeName = "领取共享 helper" } = {}) {
  if (workflow.id === "J8kY2mQ5vR7sT4pN" && workflow.meta?.jackyunRecovery === "jackyun-recovery-control-v1") entryNodeName = "固定原执行计划时间";
  if (!workflow || typeof workflow !== "object" || typeof workflow.id !== "string") throw new Error("工作流定义缺少 id");
  const entryNodes = workflow.nodes?.filter((node) => node.name === entryNodeName) ?? [];
  if (entryNodes.length !== 1) throw new Error(`${workflow.id} 必须且只能包含一个重试入口节点 ${entryNodeName}`);
  const allowed = hourlyRetryTargets.some((target) => target.workflowId === workflow.id);
  if (!allowed) {
    throw new Error(`${workflow.id} 未登记为数据下载导入工作流`);
  }

  const webhookPath = hourlyRetryWebhookPath(workflow.id);
  const existingRetryNodes = workflow.nodes.filter((node) => node.name === hourlyRetryTriggerName);
  const existingConnection = workflow.connections?.[hourlyRetryTriggerName]?.main?.[0] ?? [];
  const existingPolicy = workflow.meta?.hourlyRetryPolicy;
  if (
    existingRetryNodes.length === 1
    && existingRetryNodes[0]?.type === "n8n-nodes-base.webhook"
    && existingRetryNodes[0]?.parameters?.path === webhookPath
    && existingRetryNodes[0]?.parameters?.responseMode === "onReceived"
    && existingConnection.length === 1
    && existingConnection[0]?.node === entryNodeName
    && workflow.settings?.errorWorkflow === hourlyRetryErrorWorkflowId
    && existingPolicy?.version === "2026-09-10.safe-hourly-retry.1"
    && existingPolicy?.delayMinutes === hourlyRetryDelayMinutes
    && existingPolicy?.errorWorkflowId === hourlyRetryErrorWorkflowId
    && existingPolicy?.webhookPath === webhookPath
  ) {
    return workflow;
  }

  workflow.nodes = workflow.nodes.filter((node) => node.name !== hourlyRetryTriggerName);
  delete workflow.connections?.[hourlyRetryTriggerName];
  const entryPosition = entryNodes[0].position ?? [-500, 0];
  workflow.nodes.push({
    parameters: {
      httpMethod: "POST",
      path: webhookPath,
      responseMode: "onReceived",
      options: {},
    },
    id: stableUuid(`teruisi-hourly-retry:webhook-node:${workflow.id}`),
    name: hourlyRetryTriggerName,
    type: "n8n-nodes-base.webhook",
    typeVersion: 2.1,
    position: [entryPosition[0] - 240, entryPosition[1] + 320],
    webhookId: stableUuid(`teruisi-hourly-retry:webhook-id:${workflow.id}`),
  });
  workflow.connections ??= {};
  workflow.connections[hourlyRetryTriggerName] = { main: [[edge(entryNodeName)]] };
  workflow.settings = {
    ...(workflow.settings ?? {}),
    errorWorkflow: hourlyRetryErrorWorkflowId,
  };
  workflow.meta = {
    ...(workflow.meta ?? {}),
    hourlyRetryPolicy: {
      version: "2026-09-10.safe-hourly-retry.1",
      delayMinutes: hourlyRetryDelayMinutes,
      errorWorkflowId: hourlyRetryErrorWorkflowId,
      webhookPath,
    },
  };
  return workflow;
}

function retryClassifierCode() {
  const targets = Object.fromEntries(hourlyRetryTargets.map((target) => [
    target.workflowId,
    `http://127.0.0.1:5678/webhook/${hourlyRetryWebhookPath(target.workflowId)}`,
  ]));
  return [
    `const targets = ${JSON.stringify(targets)};`,
    `const terminalPatterns = ${JSON.stringify(terminalFailurePatterns)}.map((source) => new RegExp(source, "iu"));`,
    // Same table as terminalAlertReason(): the n8n Code node cannot import, so
    // it is inlined here from one source of truth and asserted equal in tests.
    `const alertReasons = ${JSON.stringify(terminalAlertReasons)}.map(([code, source]) => [code, new RegExp(source, "iu")]);`,
    "const alertReasonFor = (text) => (alertReasons.find(([, pattern]) => pattern.test(text)) ?? ['terminal_manual_action'])[0];",
    `const boundDownloadPattern = new RegExp(${JSON.stringify(boundDownloadFailurePattern)});`,
    "const collect = (value, output = []) => {",
    "  if (typeof value === 'string') output.push(value);",
    "  else if (Array.isArray(value)) for (const item of value) collect(item, output);",
    "  else if (value && typeof value === 'object') for (const item of Object.values(value)) collect(item, output);",
    "  return output.join(' ').slice(0, 32768);",
    "};",
    "const result = [];",
    "const droppedFailures = [];",
    "const describe = (payload, workflowId, reason, alertCode) => ({ workflowId,",
    "  workflowName: String(payload.workflow?.name ?? ''),",
    "  lastNodeExecuted: String(payload.execution?.lastNodeExecuted ?? ''),",
    "  failedExecutionId: String(payload.execution?.id ?? ''), reason,",
    "  ...(alertCode ? { alertCode } : {}) });",
    "for (const item of $input.all()) {",
    "  const payload = item.json ?? {};",
    "  const workflowId = String(payload.workflow?.id ?? '');",
    "  const mode = String(payload.execution?.mode ?? payload.trigger?.mode ?? '');",
    "  if (!targets[workflowId] || !['trigger', 'webhook'].includes(mode)) {",
    "    // 原逻辑在这里静默丢弃，现在记下来报警",
    "    if (workflowId) droppedFailures.push(describe(payload, workflowId,",
    "      targets[workflowId] ? ('触发方式 ' + mode + ' 不参与自动重试') : '该流程未接入自动重试'));",
    "    continue;",
    "  }",
    "  const failureText = collect({ error: payload.execution?.error ?? payload.trigger?.error, lastNodeExecuted: payload.execution?.lastNodeExecuted });",
    "  if (workflowId === 'J8kY2mQ5vR7sT4pN' && /API_(?:RUN_BINDING_CHANGED|STATE_EVIDENCE_INVALID|ARCHIVE_(?:CHANGED|INCOMPLETE|IDENTITY_INVALID)|TENANT_BINDING_CHANGED|FIELD_PERMISSIONS_CHANGED_RECALIBRATE|LEGACY_STATE_SCHEMA_CHANGED)/u.test(failureText)) continue;",
    "  if (workflowId === 'J8kY2mQ5vR7sT4pN' && payload.execution?.lastNodeExecuted === 'B·接口校验与五表下载' && payload.execution?.error?.description === 'JACKYUN_PREFLIGHT_RETRY_READY' && !terminalPatterns.some((pattern) => pattern.test(failureText.replaceAll('JACKYUN_PREFLIGHT_RETRY_READY', '')))) {",
    "    result.push({ json: { retryPolicy: { workflowId, retryUrl: targets[workflowId], delayMinutes: 60 }, failedExecutionId: String(payload.execution?.id ?? '') } });",
    "    continue;",
    "  }",
    "  const downloadDescription = String(payload.execution?.error?.description ?? '');",
    "  const jackyunDownloadNode = workflowId === 'J8kY2mQ5vR7sT4pN' && payload.execution?.lastNodeExecuted === 'B·接口校验与五表下载';",
    "  if (jackyunDownloadNode && boundDownloadPattern.test(downloadDescription) && !terminalPatterns.some(pattern => pattern.test(failureText.replaceAll(downloadDescription, '')))) {",
    "    result.push({ json: { retryPolicy: { workflowId, retryUrl: targets[workflowId], delayMinutes: 60, reason: 'bound_download_resume_required' }, failedExecutionId: String(payload.execution?.id ?? '') } });",
    "    continue;",
    "  }",
    "  if (jackyunDownloadNode && /fetch failed/iu.test(failureText)) continue;",
    "  if (terminalPatterns.some((pattern) => pattern.test(failureText))) {",
    "    // 终局失败（掉登录、验证码等），不该自动重试 —— 必须有人处理。",
    "    // alertCode 只决定提醒文案，不改变这里已经判定的「不重试」。",
    "    droppedFailures.push(describe(payload, workflowId, '终局失败，不会自动重试', alertReasonFor(failureText)));",
    "    continue;",
    "  }",
    "  result.push({ json: { retryPolicy: { workflowId, retryUrl: targets[workflowId], delayMinutes: 60 }, failedExecutionId: String(payload.execution?.id ?? '') } });",
    "}",
    "// 单失败 ErrorTrigger 的终局记录经 IF 进入人工分支，不进入 Wait。",
    "if (droppedFailures.length > 0) result.push({ json: { droppedFailures, noRetryTarget: true } });",
    "return result;",
    "",
  ].join("\n");
}

export function buildHourlyRetryErrorWorkflow() {
  const errorName = "数据下载导入工作流失败";
  const classifyName = "仅保留可安全自动重试的失败";
  const waitName = "等待一小时";
  const retryBranchName = "本次可安全自动重试？";
  const dispatchName = "启动新的完整工作流 execution";
  const unknownName = "重试派发结果未知转人工";
  const contextName = "读取原执行计划时间";
  const contextReadyName = "原计划核验完成？";
  const noteName = "每小时安全重试说明";
  const alertDispatchName = "转人工发钉钉提醒";
  const collectDroppedName = "收集被丢弃的终局失败";
  const dispatchUnknownAlertName = "告警-派发未知";
  const manualContextName = "原计划需要人工？";
  const prepareAlertName = "准备人工提醒参数";
  return {
    id: hourlyRetryErrorWorkflowId,
    name: "数据下载导入工作流每小时安全重试",
    nodes: [
      {
        parameters: {},
        id: stableUuid("teruisi-hourly-retry:error-trigger"),
        name: errorName,
        type: "n8n-nodes-base.errorTrigger",
        typeVersion: 1,
        position: [-540, 0],
      },
      {
        parameters: { mode: "runOnceForAllItems", jsCode: retryClassifierCode() },
        id: stableUuid("teruisi-hourly-retry:classifier"),
        name: classifyName,
        type: "n8n-nodes-base.code",
        typeVersion: 2,
        position: [-300, 0],
      },
      {
        parameters: { conditions: { options: { caseSensitive: true, typeValidation: "strict", version: 2 },
          conditions: [{ id: stableUuid("teruisi-hourly-retry:retry-branch-condition"),
            leftValue: "={{ !!$json.retryPolicy && $json.noRetryTarget !== true }}", rightValue: true,
            operator: { type: "boolean", operation: "equals" } }], combinator: "and" }, options: {} },
        id: stableUuid("teruisi-hourly-retry:retry-branch"), name: retryBranchName,
        type: "n8n-nodes-base.if", typeVersion: 2.2, position: [-160, 0],
      },
      {
        parameters: { resume: "timeInterval", amount: 1, unit: "hours" },
        id: stableUuid("teruisi-hourly-retry:wait"),
        name: waitName,
        type: "n8n-nodes-base.wait",
        typeVersion: 1.1,
        position: [-60, 0],
      },
      {
        parameters: { mode: "runOnceForAllItems", jsCode: `// Known manual-action errors route through the shared sender then StopAndError.
// All other errors still throw unchanged; no notification HTTP side channel.
const manualCodes = new Set(['retry_context_wait_expired_manual_action',
  'retry_context_unverified_manual_action','retry_reservation_result_unknown_manual_action',
  'retry_already_reserved_or_unverified_manual_action','manual_action_repeated_failure']);
const sameFailureStopThreshold = ${hourlyRetrySameFailureStopThreshold};
const sameFailureExemptWorkflowIds = ${JSON.stringify(hourlyRetrySameFailureExemptWorkflowIds)};
let knownOriginalExecutionId = '';
try {

  const pending = $('${classifyName}').first().json;
  if ($runIndex >= 72) throw new Error('retry_context_wait_expired_manual_action');
  let response;
  try {
    response = await this.helpers.httpRequest({method:'POST',url:'http://127.0.0.1:5791/coordination/retry-context',json:true,timeout:10000,returnFullResponse:true,ignoreHttpStatusErrors:true,
      headers:{'X-TERUISI-SOURCE-WORKFLOW-ID':pending.retryPolicy.workflowId,'X-TERUISI-FAILED-EXECUTION-ID':pending.failedExecutionId}});
  } catch(error) {
    const status = Number(error.statusCode ?? error.response?.statusCode ?? error.httpCode ?? 0);
    if(status >= 400 && status < 500) throw new Error('retry_context_unverified_manual_action');
    return [{json:{...pending,contextStatus:'waiting'}}];
  }
  const status = Number(response.statusCode);
  if(status >= 500) return [{json:{...pending,contextStatus:'waiting'}}];
  if(status !== 200) throw new Error('retry_context_unverified_manual_action');
  const context = response.body;
  if(context?.ok !== true || context.version !== 'teruisi-retry-context-v1' || context.workflowId !== pending.retryPolicy.workflowId
    || context.failedExecutionId !== pending.failedExecutionId || !context.originalScheduledAt || !context.originalExecutionId) throw new Error('retry_context_unverified_manual_action');
  knownOriginalExecutionId = String(context.originalExecutionId);
  // Same-failure stop. Any problem with this check degrades to the original flow:
  // it must never block a retry or turn into a manual-action code by itself.
  let repeatedFailure = false;
  if(!sameFailureExemptWorkflowIds.includes(pending.retryPolicy.workflowId)) {
    try {
      const streak = await this.helpers.httpRequest({method:'POST',url:'http://127.0.0.1:5791/coordination/retry-failure-streak',json:true,timeout:10000,returnFullResponse:true,ignoreHttpStatusErrors:true,
        headers:{'X-TERUISI-SOURCE-WORKFLOW-ID':pending.retryPolicy.workflowId,'X-TERUISI-FAILED-EXECUTION-ID':pending.failedExecutionId}});
      const body = streak?.body;
      repeatedFailure = Number(streak?.statusCode) === 200 && body?.ok === true && body.version === 'teruisi-retry-failure-streak-v1'
        && body.workflowId === pending.retryPolicy.workflowId && body.failedExecutionId === pending.failedExecutionId
        && body.stop === true && Number.isInteger(body.consecutive) && body.consecutive >= sameFailureStopThreshold;
    } catch (streakError) {
      console.warn('retry_failure_streak_check_degraded: ' + String(streakError?.message ?? streakError).slice(0, 120));
    }
  }
  if(repeatedFailure) throw new Error('manual_action_repeated_failure');
  let reservation;
  try {
    reservation = await this.helpers.httpRequest({method:'POST',url:'http://127.0.0.1:5791/coordination/reserve-retry',json:true,timeout:10000,returnFullResponse:true,ignoreHttpStatusErrors:true,
      headers:{'X-TERUISI-SOURCE-WORKFLOW-ID':pending.retryPolicy.workflowId,'X-TERUISI-FAILED-EXECUTION-ID':pending.failedExecutionId,'X-TERUISI-RETRY-EXECUTION-ID':String($execution.id)}});
  } catch { throw new Error('retry_reservation_result_unknown_manual_action'); }
  if(pending.retryPolicy.workflowId === 'J8kY2mQ5vR7sT4pN' && reservation.statusCode === 200) {
    if(['completed','accepted'].includes(reservation.body?.reservationStatus)) return [];
    if(reservation.body?.reservationStatus === 'waiting') return [{json:{...pending,contextStatus:'waiting',nextRetryDelayMinutes:reservation.body.nextRetryDelayMinutes}}];
  }
  if(reservation.statusCode !== 200 || reservation.body?.reservationStatus !== 'reserved'
    || reservation.body.failedExecutionId !== pending.failedExecutionId || reservation.body.retryExecutionId !== String($execution.id)) throw new Error('retry_already_reserved_or_unverified_manual_action');
  return [{json:{...pending,...context,contextStatus:'verified'}}];
} catch (error) {
  const code = error?.message ?? '';
  if (manualCodes.has(code)) {
    const p = $('${classifyName}').first().json ?? {};
    // Route only these known errors through the common sender, then fail
    // with this same code. Unrecognized errors still throw unchanged.
    return [{ json: { manualAction: { code, workflowId: p.retryPolicy?.workflowId,
      failedExecutionId: p.failedExecutionId,
      logicalExecutionId: knownOriginalExecutionId || p.originalExecutionId || p.failedExecutionId }, terminalCode: code } }];
  }
  throw error;
}
` },
        id: stableUuid("teruisi-hourly-retry:original-context"), name: contextName,
        type: "n8n-nodes-base.code", typeVersion: 2, position: [160, 0],
      },
      {
        parameters: { conditions: { options: { caseSensitive: true, typeValidation: "strict", version: 2 },
          conditions: [{ id: stableUuid("teruisi-hourly-retry:context-check"), leftValue: "={{ $json.contextStatus }}", rightValue: "verified", operator: { type: "string", operation: "equals" } }], combinator: "and" }, options: {} },
        id: stableUuid("teruisi-hourly-retry:context-ready"), name: contextReadyName,
        type: "n8n-nodes-base.if", typeVersion: 2.2, position: [380, 0],
      },
      {
        parameters: {
          method: "POST",
          url: "={{ $json.retryPolicy.retryUrl }}",
          sendBody: true, specifyBody: "json",
          jsonBody: "={{ {version:$json.version,workflowId:$json.workflowId,failedExecutionId:$json.failedExecutionId,originalScheduledAt:$json.originalScheduledAt,originalExecutionId:$json.originalExecutionId,...($json.retryPolicy.workflowId === 'J8kY2mQ5vR7sT4pN' ? {retryDispatchExecutionId:String($execution.id)} : {})} }}",
          options: { timeout: 10000 },
        },
        id: stableUuid("teruisi-hourly-retry:dispatch"),
        name: dispatchName,
        type: "n8n-nodes-base.httpRequest",
        typeVersion: 4.2,
        position: [180, 0],
        retryOnFail: false,
        onError: "continueErrorOutput",
      },
      {
        parameters: { errorMessage: "={{ $('准备人工提醒参数').item.json.terminalCode }}" },
        id: stableUuid("teruisi-hourly-retry:dispatch-unknown"),
        name: unknownName,
        type: "n8n-nodes-base.stopAndError",
        typeVersion: 1,
        position: [420, 140],
      },
      {
        parameters: { conditions: { options: { caseSensitive: true, typeValidation: "strict", version: 2 }, conditions: [{
          id: stableUuid("teruisi-hourly-retry:jackyun-backoff-condition"),
          leftValue: "={{ $json.retryPolicy?.workflowId === 'J8kY2mQ5vR7sT4pN' && Number.isInteger($json.nextRetryDelayMinutes) && $json.nextRetryDelayMinutes > 0 && $json.nextRetryDelayMinutes <= 240 }}",
          rightValue: true, operator: { type: "boolean", operation: "equals" } }], combinator: "and" }, options: {} },
        id: stableUuid("teruisi-hourly-retry:jackyun-backoff-condition"), name: "吉客云需要继续退避？", type: "n8n-nodes-base.if", typeVersion: 2.2, position: [380, 220],
      },
      {
        parameters: { resume: "timeInterval", amount: "={{ $json.nextRetryDelayMinutes }}", unit: "minutes" },
        id: stableUuid("teruisi-hourly-retry:jackyun-backoff"), name: "等待吉客云下一次允许时间", type: "n8n-nodes-base.wait", typeVersion: 1.1, position: [600, 220],
      },
      {
        parameters: {
          content: "## 失败后每 60 分钟安全重跑\n仅接收已登记的数据下载/导入工作流的定时或自动重试失败。等待 1 小时后，通过 127.0.0.1:5678 的专用 Webhook 创建新的完整 execution，并重新经过共享 helper 领取门禁；新 execution 再失败会重新进入本流程，成功后不会产生下一轮。吉客云仅在 DPAPI 登录前的临时失败已由 helper 核验零业务效果并 create-only 闭合时允许重试。验证码、安全验证、密码或登录被拒、凭据读取/损坏、店铺身份不符、跨店、任务歧义、业务点击或提交结果未决、来源未就绪及需要人工确认的内容完整性错误仍停止自动重试。不得改成失败节点重试，不得绕过 A 或直接调用业务 helper。发布时先发布本错误工作流，再更新当前正式目标工作流；未采用的兼容模板继续保持未激活。",
          height: 280,
          width: 760,
          color: 3,
        },
        id: stableUuid("teruisi-hourly-retry:note"),
        name: noteName,
        type: "n8n-nodes-base.stickyNote",
        typeVersion: 1,
        position: [-540, -360],
      },
      {
        parameters: {
          // The sole variable is validated base64, never raw error text.
          // Adopt this versioned repository checkout and its sibling dependencies
          // before enabling the workflow. No D:/teruisi-ops fallback.
          command: '={{ \'pwsh.exe -NoProfile -NonInteractive -File "D:\\\\运营管理系统\\\\tools\\\\n8n-manual-action-alert.ps1" -Execute -PayloadBase64 "\' + $json.manualAlertPayloadBase64 + \'"\' }}',
          executeOnce: false,
        },
        id: "a1e7c0d4-6b2f-4e8a-9c31-5d0f8b7a2e64",
        name: alertDispatchName,
        type: "n8n-nodes-base.executeCommand",
        typeVersion: 1,
        position: [660, 220],
        retryOnFail: false,
        onError: "continueErrorOutput",
      },
      {
        parameters: {
          jsCode: `// 出口四：筛选节点原本直接 continue 掉的失败在这里转为告警。
// 这些是 terminalPatterns 命中的终局失败（掉登录、验证码、额度耗尽等不该
// 自动重试的），或流程不在 targets 白名单里。原逻辑连 execution 失败都不留，
// 而这一类恰恰最需要人介入。
const dropped = $input.first().json?.droppedFailures ?? [];
// terminalCode 同时是末端 stopAndError 写进 execution 的错误文案：必须与实际告警
// 原因码一致，不能写死成「重试 Webhook 派发结果未知」——那会让终局失败的 execution
// 看起来像是派发出了问题。
return dropped.map((item) => {
  const code = item.reason === '终局失败，不会自动重试'
    ? (item.alertCode || 'terminal_manual_action') : 'execution_mode_not_automatic';
  return { json: { manualAction: {
    workflowId: item.workflowId, failedExecutionId: item.failedExecutionId,
    logicalExecutionId: item.originalExecutionId || item.failedExecutionId, code,
  }, terminalCode: code } };
});`,
        },
        id: "b2f8d1e5-7c3a-4f9b-8d42-6e1a9c8b3f75",
        name: collectDroppedName,
        type: "n8n-nodes-base.code",
        typeVersion: 2,
        position: [160, 220],
      },
      {
        parameters: {
          jsCode: `// 重试 Webhook 可能已被受理，禁止自动再次 POST —— 必须人工核查。
const p = $('${contextName}').item.json ?? {};
return [{ json: { manualAction: { workflowId: p.retryPolicy?.workflowId,
  failedExecutionId: p.failedExecutionId, logicalExecutionId: p.originalExecutionId || p.failedExecutionId,
  code: 'retry_dispatch_result_unknown' },
  terminalCode: 'dispatch result unknown: 原重试 Webhook 可能已受理，需要人工核查 execution；禁止自动再次 POST' } }];`,
        },
        id: "c3a9e2f6-8d4b-4a1c-9e53-7f2b0d9c4a86",
        name: dispatchUnknownAlertName,
        type: "n8n-nodes-base.code",
        typeVersion: 2,
        position: [420, 220],
      },
      {
        parameters: { conditions: { options: { caseSensitive: true, typeValidation: "strict", version: 2 },
          conditions: [{ id: stableUuid("teruisi-hourly-retry:manual-context-check"), leftValue: "={{ Boolean($json.manualAction) }}", rightValue: true,
            operator: { type: "boolean", operation: "equals" } }], combinator: "and" }, options: {} },
        id: stableUuid("teruisi-hourly-retry:manual-context"), name: manualContextName,
        type: "n8n-nodes-base.if", typeVersion: 2.2, position: [380, -200],
      },
      {
        parameters: { mode: "runOnceForAllItems", jsCode: `const workflows = ${JSON.stringify(hourlyRetryTargets.map(t => t.workflowId))};
// 必须与 n8n-manual-action-alert.ps1 的 $hints 键集合完全一致：脚本对不认识的
// code 返回 invalid_payload，那会让告警一条都发不出去。测试逐键比对两侧。
const codes = ['terminal_manual_action','execution_mode_not_automatic','retry_dispatch_result_unknown',
  'retry_context_wait_expired_manual_action','retry_context_unverified_manual_action',
  'retry_reservation_result_unknown_manual_action','retry_already_reserved_or_unverified_manual_action',
  'manual_action_challenge','manual_action_credential','manual_action_locked',
  'manual_action_identity','manual_action_submit_unknown','manual_action_source_not_ready',
  'manual_action_session_absent','manual_action_login_pending','manual_action_content_invalid',
  'manual_action_repeated_failure'];
// 逐条校验、逐条产出：sender 的 executeOnce=false，每条 item 调一次脚本，
// 所以合法条目各自都会发出去。整批 throw 会让同批合法告警一起发不出去
// （失败点在 sender 上游），那是「终局但人收不到通知」——只满足要求的一半。
// 被拒条目不静默丢弃：计数并在最后用原错误码抛出，保持终局性。
const rejected = [];
const prepared = [];
for (const [index, item] of $input.all().entries()) {
  const p = item.json.manualAction;
  const invalid = !p || !workflows.includes(p.workflowId) || !codes.includes(p.code)
    || !/^[1-9][0-9]{0,19}$/.test(String(p.logicalExecutionId))
    || !/^[1-9][0-9]{0,19}$/.test(String(p.failedExecutionId));
  if (invalid) { rejected.push(index); continue; }
  const payload = {version:1, workflowId:p.workflowId, logicalExecutionId:String(p.logicalExecutionId),
    failedExecutionId:String(p.failedExecutionId), code:p.code};
  const encoded = Buffer.from(JSON.stringify(payload), 'utf8').toString('base64');
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(encoded) || encoded.length > 8192) { rejected.push(index); continue; }
  const terminalCode = codes.includes(item.json.terminalCode) ? item.json.terminalCode
    : 'dispatch result unknown: 原重试 Webhook 可能已受理，需要人工核查 execution；禁止自动再次 POST';
  prepared.push({json:{manualAlertPayloadBase64:encoded, terminalCode}, pairedItem:{item:index}});
}
// 一条都不合法时行为与原先一致：直接终局，没有可发的告警。
if (!prepared.length) throw new Error('manual_alert_payload_invalid');
if (rejected.length) console.warn('manual_alert_payload_invalid items=' + rejected.join(','));
return prepared;` },
        id: stableUuid("teruisi-hourly-retry:prepare-alert"), name: prepareAlertName,
        type: "n8n-nodes-base.code", typeVersion: 2, position: [660, 0],
      },
    ],
    connections: {
      [errorName]: { main: [[edge(classifyName)]] },
      [classifyName]: { main: [[edge(retryBranchName)]] },
      [retryBranchName]: { main: [[edge(waitName)], [edge(collectDroppedName)]] },
      [waitName]: { main: [[edge(contextName)]] },
      [contextName]: { main: [[edge(manualContextName)]] },
      [manualContextName]: { main: [[edge(prepareAlertName)], [edge(contextReadyName)]] },
      [contextReadyName]: { main: [[edge(dispatchName)], [edge("吉客云需要继续退避？")]] },
      ["吉客云需要继续退避？"]: { main: [[edge("等待吉客云下一次允许时间")], [edge(waitName)]] },
      ["等待吉客云下一次允许时间"]: { main: [[edge(contextName)]] },
      [dispatchName]: { main: [[], [edge(dispatchUnknownAlertName)]] },
      [dispatchUnknownAlertName]: { main: [[edge(prepareAlertName)]] },
      [prepareAlertName]: { main: [[edge(alertDispatchName)]] },
      [alertDispatchName]: { main: [[edge(unknownName)], [edge(unknownName)]] },
      [collectDroppedName]: { main: [[edge(prepareAlertName)]] },
    },
    pinData: {},
    active: false,
    settings: {
      executionOrder: "v1",
      timezone: "Asia/Shanghai",
      callerPolicy: "workflowsFromSameOwner",
    },
    meta: {
      templateCredsSetupCompleted: true,
      hourlyRetryPolicy: {
        version: "2026-09-10.safe-hourly-retry.1",
        delayMinutes: hourlyRetryDelayMinutes,
        targetWorkflowIds: hourlyRetryTargets.map((target) => target.workflowId),
      },
    },
    tags: [],
  };
}
