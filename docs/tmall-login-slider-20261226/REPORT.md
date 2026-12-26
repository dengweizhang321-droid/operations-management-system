# 天猫登录「向右滑动验证」滑块接入

状态：2026-12-26 在独立开发分支 `codex/tmall-login-slider-20261226` 完成；未合并到 `main`，未上线。

## 来源与范围

用户提供的 `小特天猫滑块.zip` 包含 `slider_assist.py`、`README.md`、`demo.py`。原实现是 Python Playwright 同步 API，只处理阿里 NoCaptcha 的「向右滑动验证」全文滑块：`#nc_1_n1z` 把手 + `#nc_1_n1t` 轨道，拖到最右端；不是拼图缺口，也不处理短信、扫码、旋转、点选等其他验证。

本仓库天猫工作流运行在 Node/TypeScript + playwright-core，Mac 登录由 `workflow-vault` 保管工具提交凭据。因此把滑块逻辑移植为 `tools/tmall-slider-assist.ts`，不引入 Python 运行时，也不修改外部 Swift 保管工具。

## 改动

- 新增 `tools/tmall-slider-assist.ts`：
  - 移植 `try_solve`：在所有 frame 中寻找可见的全文滑块，自动加 iframe 偏移，使用 `page.mouse` 可信输入拖动（smoothstep 缓动、y 抖动、偶发微停顿、小概率超调），松手后按成功/失败文案或 `btn_ok` 类名判定；失败时点击框体重试，最多 2 次。
  - 返回 `{ status: "solved" | "failed" | "not_found", attempts, detail }`，不落页面文字、URL 或 Cookie。
  - `runTmallVaultLoginWithSlider`：先处理页面上已出现的全文滑块，再调用保管工具；保管工具报 `challenge_present` 后只尝试滑块，不再二次调用保管工具，避免密码重复提交。
- `tools/tmall-product-master-export.ts`：`ensureTmallSellerSession` 的 Mac 保管工具分支接入滑块；滑块通过后仍等待进入千牛业务域名，再进入出售中列表并核验店铺身份。失败、未找到或通过后仍未确认登录，均抛 `waiting_login` 转人工。
- `tools/tmall-session-renewal.ts`：提前续登接入同一逻辑；只有滑块通过且进入千牛业务域名后才继续确认续登，否则返回 `needs_human`。
- `tools/tmall-alimama-login.ts`：Mac 保管工具登录阿里妈妈时，若持续检测到验证且页面是该全文滑块，尝试一次；通过后重新等待验证消失并继续核验店铺身份；失败或不是该滑块仍按原规则停止。Windows DPAPI 等其他登录模式保持原失败关闭规则。
- `tools/tmall-saved-login.ts`：`trackTmallChallenge` 增加 `reset()`，滑块通过后重新计算验证持续时间，避免用旧的计时立即误判。
- `docs/规范/导入与自动化.md`：补充上述 Mac 天猫登录滑块例外及边界。
- 新增/补充测试：`tests/tmall-slider-assist.test.ts`、`tests/tmall-login-renewal.test.ts`、`tests/tmall-alimama-login.test.ts`。

## 检查

- 本次新增 16 项测试全部通过：
  - 滑块模块 9 项：轨迹、结果判定、not_found/延迟出现、一次通过、iframe 偏移、失败重试与两次失败、超时、保管工具错误筛选、提交后不二次调用保管工具。
  - 提前续登 3 项：滑块通过后进入千牛才续登；滑块失败或通过后仍未确认登录则转人工；滑块通过后等待千牛业务域名。
  - 阿里妈妈登录 4 项：提交后滑块通过、滑块失败、提交前滑块通过后再提交一次、滑块报成功但验证仍在时不重复拖动。
- 连同现有天猫登录、登录窗口、每日任务执行器与页面回调检查共 123 项：121 通过、2 跳过、0 失败。
- 修改的 TypeScript 文件 ESLint 退出码 0。
- 本机 Chrome 无头模式、完全本地的合成滑块页验证通过：
  - 同源 iframe：一次拖动通过，把手到达最右端，页面显示「验证通过」；无滑块页返回 `not_found`。
  - 跨源 iframe（两个本地端口）：一次拖动通过。
  - 首次失败后点击框体重试：第二次通过，`attempts=2`。
  - 两次都失败：返回 `failed`、`attempts=2`，页面显示「验证失败，点击框体重试」。
- 未访问真实天猫登录页，未操作任何店铺浏览器、Cookie、账号或密码；未运行真实店铺登录/续登/推广任务。
- TypeScript 全仓检查存在与本任务无关的既有错误；本次修改文件没有新增类型错误（以过滤后的 `tsc --noEmit` 输出核对）。

## 已知边界与风险

- 只处理「向右滑动验证」全文滑块；拼图、短信、扫码、旋转、点选等仍转人工。
- 原包 README 明确说明：真实天猫登录成功场景尚未验证通过，原仓库真实 punish 页两次尝试被拒；本地假滑块用例全绿不代表平台一定放行。本次同样未在真实店铺验证，实际效果需上线后由用户观察。
- 滑块通过后仍以真实业务页面和店铺身份为准；若滑块通过但未进入千牛/阿里妈妈，仍转人工，不会继续业务点击。
- 保管工具报 `challenge_present` 后不再二次调用保管工具；若滑块实际出现在凭据提交之前且保管工具因此未提交，本次只清除滑块，不重新提交密码，任务仍转人工。

## 上线影响（尚未执行）

- 改动范围：`tools/`、`tests/`、`docs/`；无前端、无 Django、无迁移、无依赖变化。
- 若后续获合并与上线授权：需要重启 5791 自动导入辅助服务（需空闲）；网页和 Django 不重启，无迁移、无依赖更新。
- 未执行：合并到 `main`、推送 `origin/main`、前移本机外层仓库 `main`、`mac_publish.py publish`、重启任何服务。
