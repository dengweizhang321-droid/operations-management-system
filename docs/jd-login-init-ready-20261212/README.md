# 京东自动登录等待登录页初始化（2026-12-12）

状态：已合并到 `main`，未上线。

## 现象

`jd-logistics-daily` 2026-12-12 08:50 失败，失败码 `JD_LOGISTICS_LOGIN_NOT_COMPLETED_MANUAL_ACTION`：会话失效，提交一次后在登录页停留约 75 秒，没有拒绝、锁定或验证提示。09:05 客服任务用同一账号、同一 Profile 自动登录成功。2026-11-28 在 Windows 上有相同现象（`docs/jd-logistics-login-not-completed-20261128/REPORT.md`），当时只处理了失败后的闭合和等待计数。

## 原因（推断）

- 商家登录页先渲染可点的登录按钮，再请求 `passport.jd.com/login/component/v1/init` 取得公钥、会话号和验证码配置。原登录只等密码框可见。
- 浏览器缓存中，成功的登录都有验证码组件上报 `jcapmonitor.m.jd.com/web_jcap_report`，08:50 没有。
- 在空白 Profile 中扣住 init 响应、填入假值并点击，且拦截点击后的全部外发请求：页面不打开验证码，直接发出 `loginSubmit`，没有可见提示。
- 08:50 没有页面快照，因此不能完全证实当次就是这个原因。

## 改动

- `tools/jd-login-page.ts`（新）：登录页就绪等待、失败诊断截图。
- `tools/jd-logistics-session.ts`、`tools/jd-saved-login.ts`：macOS 钥匙串登录提交前等待就绪；未完成登录时截图。入仓监控在等待后重新核验任务所有权和登录域名。仍最多提交一次，失败码不变。
- `docs/规范/导入与自动化.md`：补充规则。

外部程序 `workflow-vault` 未改动。

## 检查

- `tests/jd-login-page.test.ts` 6 项通过（含真实 Chrome 加载合成页面）；`tests/jd-logistics-session.test.ts` 设置 `CHROME_PATH` 后 29 项通过；`tests/jd-saved-login.test.ts`、`tests/jackyun-mac-vault.test.ts` 通过。
- `tests/jd-logistics-zero-effect-closure.test.ts` 有 2 项失败，未改动的 `main`（9db0b75）同样失败。
- eslint 对改动文件无问题；`tsc --noEmit` 输出与 `main` 一致。
- 空白 Profile 打开真实京东登录页（不填写、不点击），两种入口均约 1.6 秒判定就绪。
- 未用真实账号验证完整登录。
