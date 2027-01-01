# 京东自营：未提交密码的登录失败改为可重试

状态：代码已在分支 `codex/jd-selfop-login-gate-retryable-20270101`，未合并、未上线。

## 2027-01-01 当天事实

- 任务 `jd-self-operated-daily`（账号 `jd-self-operated-masitu`），logical_run `9931caea-8a63-40b0-bed3-b361dc7d0a74`，08:40 定时触发，只有一次执行（08:40:02–08:41:06），结果 `needs_human`，原因 `JD_SELF_OPERATED_LOGIN_MANUAL_ACTION`。
- `purchase_orders`、`reconciliation`、`enterprise_sales` 已入库并核验。
- `supply_chain_inventory` 在 08:41:06 因登录态错误失败。`vc_product_master` 没有执行，按 `skipped_needs_human` 上报并沿用同一失败码。
- 失败截图只有 5.8KB（往日约 160KB），基本是白屏；`outputs/autoimport/jd-login-failures/` 当天没有新截图。

## 根因

`tools/autoimport/jd-self-operated-runner.ts` 的 `classifyJdSelfOperatedError` 把 `surface_pending`、`session_absent`、`login_form_missing`、`login_control_unusable` 判为需人工。这四种情况都没有提交密码。[导入与自动化](../规范/导入与自动化.md)列出的需人工情形不含它们，客服链路的 `sessionNeedsHuman` 也把它们当作普通失败。`needs_human` 任务不会自动重排，所以一次白屏让任务停了一整天。

## 改动

- 需人工的登录原因只保留 `challenge_present`、`credential_rejected`、`temporarily_locked`、`post_submit_unconfirmed`，失败码不变。
- 另外四种改为 `needsHuman: false`。按现有登录提示文案，失败码为 `JD_SELF_OPERATED_RUN_LOGIN_NOT_COMPLETED`。
- 登录闸错误只按原因判定，不再落到文案匹配。
- 非登录闸错误的判定不变，包括 `isJdInteractiveBrowserFailure` 的文案兜底（“尚未登录”“请…登录”仍判需人工）和显式的 `JD_SELF_OPERATED_LOGIN_MANUAL_ACTION`。

## 行为影响

- 某来源遇到这四种失败后，同一次执行继续尝试剩余来源，不再跳过。
- 任务在当天每小时重试一次，直到 23:00，只重试未成功的来源。当天的登录尝试次数会增加。重试中一旦提交了密码而未确认登录，或出现验证码、凭据被拒、账号锁定，仍立即转人工。
- 采购单、对账单、企业购三个采集器跳转到登录页时，仍抛 `JD_SELF_OPERATED_LOGIN_MANUAL_ACTION` 并转人工，VC 商品列表同样。如果会话确实已失效（不只是页面没渲染），同一次执行里后续来源仍可能以需人工结束。
- 上线不会改变已经是 `needs_human` 的任务，需管理员重新排队。

## 检查

- `tests/jd-self-operated-autoimport-runner.test.ts` 7 项通过。
- 两个改动的 TypeScript 文件 ESLint 通过；全仓 `tsc --noEmit` 有 178 条报错，没有一条指向这两个文件。
- 没有做功能验收或业务回查。
