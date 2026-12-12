# tsx 下页面回调报 `__name is not defined`（2026-12-12）

状态：已合并到 `main`；上线以 `MAC-PUBLISHED.json` 回执为准。

## 原因

自动导入 helper 以 `node --import tsx` 运行。tsx 给具名函数和赋给常量的箭头函数加上 `__name(...)` 包装；这类代码作为回调传入页面执行时，页面里没有 `__name`，直接抛错。

## 受影响位置

用 tsx 自带的 esbuild 按相同选项转换 `tools/`、`lib/` 全部 TypeScript，再检查 62 处页面回调（`evaluate`、`evaluateAll`、`waitForFunction`、`addInitScript` 等）：

| 分类 | 位置 | 后果 |
| --- | --- | --- |
| 已静默失效 | `tools/tmall-saved-login.ts` `probeLoginFrame` | 验证码识别恒为否；浏览器已存密码的自动登录恒报「无登录表单」。凭据被拒、锁定识别在另一个回调，未受影响 |
| 已静默失效 | `tools/tmall-alimama-login.ts` macOS 分支切换「密码登录」标签 | 从不切换 |
| 已静默失效 | `tools/jd-saved-login.ts` `inspectFrameState` | 京东的验证码、凭据被拒、锁定三项识别全部恒为否，只能等到超时报「未完成登录」 |
| 会直接报错 | 无 | — |
| 不受影响 | 其余 59 处 | 回调内没有具名函数 |

`tools/*.mjs` 的页面回调由 `node` 直接运行，不经 tsx，不受影响。吉客云脚本以字符串传入页面，也不受影响。

## 修法

不采用全局 `__name` 垫片，只改上述 3 处回调，把内部函数写成对象方法（tsx 不包装）。理由：

- 回调自身完整，对现有页面、iframe、新页面、导航后和 CDP 接管的页面都有效，无需逐一注入；也不在商家后台页面留下额外的全局变量。
- 垫片会把三处识别原样恢复，而京东的识别原样恢复会出故障：京东物流登录页 `wl.jdl.com/login` 带有隐藏的手机登录 iframe，其中「获取验证码」命中京东规则，物流任务每次登录都会在提交前转为「需人工」。

## 误报评估与处理

用临时浏览器打开真实登录页核对，未输入或提交任何内容，未使用店铺 profile。

| 页面 | 默认状态 | 切到「短信登录」 |
| --- | --- | --- |
| 阿里妈妈 `one.alimama.com` | 无误报 | 原规则把短信验证码输入框当成验证码拦截；已修正，并确认能切回密码框 |
| 千牛 `loginmyseller.taobao.com` | 无误报 | 无误报 |
| 京东商家、京东主站登录页 | 无误报 | 判为需人工；凭据工具在该状态下同样会停止 |
| 京东物流 `wl.jdl.com/login` | 隐藏 iframe 误报；已排除 | 判为需人工 |

据此同时收紧判断：

- 天猫、阿里妈妈：`inspectTmallLoginPageState` 报出的验证码须持续 5 秒才停止（淘宝会短暂出现自动通过的风控 iframe）；千牛原有的页面文字检查仍是命中即停；阿里妈妈页面已证明店铺身份时不因疑似文案停止；疑似验证码期间不提交凭据，也不清空登录。
- 京东：只在 `passport.jd.com`、`passport.shop.jd.com` 且实际显示的 frame 内判断，不看业务页（聊天记录、商品名可能含相同文字）。业务页上的验证码仍由各任务原有检查处理。

## 检查

- 新增 `tests/tsx-page-callbacks.test.ts`：扫描 `tools/`、`lib/`，出现同类写法即失败；并在 tsx 下用真实 Chrome 覆盖页面、iframe、新标签、导航后、CDP 接管和标签切换。换回旧源码时 4 项全部失败。`tests/jd-login-page.test.ts`、`tests/tmall-alimama-login.test.ts` 增加相应用例；后者两项原有测试补注入参数，断言未改。
- 天猫、京东、吉客云、自动导入相关测试与 `main`（bd396f6）对照：新增 8 项通过，失败项名单一致（124 项，均为 `main` 已有）。
- `tsc --noEmit` 错误数与 `main` 相同（173）；改动文件 eslint 通过。

## 未验证

- 登录后的阿里妈妈、千牛业务页，以及真实出现验证码时的页面。千牛自动登录后等待「出售中」期间，若业务页长期存在疑似验证码的 iframe 或输入框，会转为需人工。
- 修复后的真实店铺登录。

## 发布就绪说明

- 已发布提交 `bd396f6`；本次合并是其后的唯一改动，共 3 个功能与文档提交、1 个状态更新和 1 个合并提交。
- 需生效的文件：`tools/jd-saved-login.ts`、`tools/tmall-alimama-login.ts`、`tools/tmall-product-master-export.ts`、`tools/tmall-saved-login.ts`，属于辅助工具；其余为 `tests/`、`docs/`，只同步。
- 发布时只重启 5791 自动导入 helper，要求其空闲；不重启前端和 Django，无迁移、无依赖变化。
- 没有删除或改名的文件，没有需要重启却只会被同步的改动。
