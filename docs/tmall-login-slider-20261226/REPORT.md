# 天猫/京东登录滑块与图标点选接入

状态：2026-12-27 00:49:46 已合并到 `main` 并上线（提交 `f3735a60`）；发布回执见运行副本 `.runtime/mac-pg-runtime/MAC-PUBLISHED.json`。

## 来源与范围

用户先用 `小特天猫滑块.zip` 提出天猫登录滑块需求，随后用 `天猫京东过滑块-2026-12-26.zip` 更换为天猫 + 京东版本。新包包含：

- `slider_assist.py`：天猫 NoCaptcha「向右滑动验证」全文滑块（`#nc_1_n1z` + `#nc_1_n1t`），新版增加从失败文案提取 `error:xxx` 短码。
- `jd_slider_assist.py`：京东 jcap 拖拽箭头填充拼图（`#main_img` / `#slot_img` / `img.move-img`），用 `ddddocr` 定位缺口。
- `jd_icon_assist.py` + `jd_icon_assets/u2netp.onnx`：京东 jcap「请点击上图中的：」图标点选，用 U2NetP 显著性分割 + 多尺度模板匹配 + 颜色直方图重排定位。
- `requirements.txt`：`patchright==1.62.3`、`ddddocr==1.6.1`；模型与样例图出处见 `jd_icon_assets/README.md`。

本仓库运行在 Node/TypeScript + playwright-core，Mac 登录由 `workflow-vault` 保管工具提交凭据。因此：

- 天猫直接运行新包最新 `slider_assist.py`（原样保留），由 `tmall_slider_runner.py` 通过店铺 Chrome 的 loopback CDP 端口接管现有页面；旧的 TypeScript 滑块实现已删除，`tools/tmall-slider-assist.ts` 只做启动、解析短 JSON 和保管工具接线。
- 京东拼图/图标的 DOM 检查、鼠标拖动/点击、结果等待、刷新移植为 TypeScript，复用现有 Node Playwright 页面；只有图像识别走本地 Python worker（`tools/slider_vision/vision_worker.py`），复用原包的 `locate_offset` 与 `locate_click_point`。
- `patchright` 仅用于最新天猫脚本的 CDP 连接，不下载浏览器，不启动第二个浏览器。
- 不修改外部 Swift 保管工具。

## 改动

### 天猫

- `tools/tmall-slider-assist.ts`：改为薄适配器，启动 `tmall_slider_runner.py` 并解析短 JSON；旧的 TypeScript 滑块实现（轨迹、iframe 坐标、重试等）已删除。最新 `slider_assist.py` 原样放在 `tools/slider_vision/slider_assist.py`，失败码提取由最新脚本自身完成。
- `tools/tmall-product-master-export.ts`：`ensureTmallSellerSession` 的 Mac 保管工具分支接入；滑块通过后仍等待进入千牛业务域名，再进入出售中列表并核验店铺身份。验证文案识别补充「向右滑动验证」「请按住滑块」「拖动到最右边」「动态验证码」。
- `tools/tmall-session-renewal.ts`：提前续登接入同一逻辑；只有滑块通过且进入千牛业务域名后才继续确认续登，否则 `needs_human`。
- `tools/tmall-alimama-login.ts`：Mac 保管工具登录阿里妈妈时，若持续检测到验证且页面是该全文滑块，尝试处理；通过后重新等待验证消失并继续核验店铺身份；失败或不是该滑块仍按原规则停止。Windows DPAPI 等其他登录模式保持原失败关闭规则。
- `tools/tmall-saved-login.ts`：`trackTmallChallenge` 增加 `reset()`，滑块通过后重新计算验证持续时间。

### 京东

- `tools/jd-captcha-vision.ts`：本地 Python worker 调用、图片字节获取（data URL 或页面同上下文 HTTP）、iframe 偏移、页面文案/结果判定等共享工具。
- `tools/jd-slider-assist.ts`：移植 `jd_slider_assist.py`：三贝塞尔 + smoothstep 轨迹、按下/拖动/松开、结果等待、失败后等刷新再拖，最多 2 次；缺口识别交给 Python `ddddocr`。
- `tools/jd-icon-assist.ts`：移植 `jd_icon_assist.py`：按原图/显示缩放换算点击坐标、单次点击、结果等待、失败后刷新再点，最多 2 次；图标定位交给 Python U2NetP/OpenCV。
- `tools/jd-captcha-assist.ts`：`hasJdCaptcha` 只探测京东 jcap 拼图/图标 DOM；`solveJdLoginCaptcha` 先拼图、后图标（拼图没过时页面也可能换成点选题，所以两个都试），共享 30 秒预算。
- `tools/jd-saved-login.ts`：`ensureJdStoreAuthenticatedSession` 的 Mac 保管工具分支接入。保管工具报 `challenge_present` 或提交后未确认且出现 jcap DOM 时尝试一次；通过后必须确认验证文案消失且进入真实业务页面，才返回已认证。失败、不是 jcap 或通过后未确认仍抛 `JdLoginGateError`（`challenge_present`）转人工；报 `challenge_present` 后不再二次调用保管工具。
- `tools/jd-logistics-session.ts`：物流登录守卫同样在已尝试登录且出现 jcap DOM 时尝试一次；通过并确认验证消失后继续原业务帧核验，否则保留 `JD_LOGISTICS_LOGIN_CHALLENGE_MANUAL_ACTION`。
- `tools/slider_vision/`：原包最新 `slider_assist.py`、`jd_slider_assist.py`、`jd_icon_assist.py`、`jd_icon_assets/u2netp.onnx`（SHA-256 `309c8469258dda742793dce0ebea8e6dd393174f89934733ecc8b14c76f4ddd8`）、模型 README 与样例图；新增 `tmall_slider_runner.py`、`vision_worker.py`、`requirements.txt`、`README.md`。
- `backend/requirements.txt`：增加 `patchright==1.62.3`（最新天猫 `slider_assist.py` 的 CDP 连接）与 `ddddocr==1.6.1`（带入 onnxruntime、opencv-python、numpy、Pillow）。

### 规范与测试

- `docs/规范/导入与自动化.md`：补充 Mac 天猫登录全文滑块、京东 jcap 拼图/图标点选的授权例外与边界。
- 新增 `tests/tmall-slider-assist.test.ts`、`tests/jd-captcha-assist.test.ts`；补充 `tests/tmall-login-renewal.test.ts`、`tests/tmall-alimama-login.test.ts`。

## 反审修复

1. **天猫失败分类不准确**：原失败文案「向右滑动验证未通过」不含「滑块」，`classifyTmallDailyFailure` 会归为 `MANUAL_ACTION_LOGIN_PENDING`（仍是需人工，但提醒口径错误）。已统一改为「天猫登录滑块验证未通过/已通过但登录尚未确认」，并加测试断言归为 `MANUAL_ACTION_CHALLENGE`。
2. **调用保管工具前预拖动有干扰静默风控的风险**：已移除预拖动；只有保管工具报 `challenge_present` 后才尝试滑块。若滑块本来就在凭据提交前出现、保管工具因此没有提交，本次只清除滑块，不重新提交密码，任务仍转人工。
3. **滑块页文案识别偏窄**：千牛登录的验证文案识别补充「向右滑动验证」「请按住滑块」「拖动到最右边」「动态验证码」，避免主页面不在登录域名时提前超时。
4. **京东只处理 jcap DOM**：`hasJdCaptcha` 只认 `#main_img/#slot_img/img.move-img` 与 `#cpc_img/.cpc-img-overlay/#captcha_dom .tip_pic`；短信、扫码、其他滑块/点选仍走原失败关闭路径。
5. **京东提交后不二次提交密码**：保管工具报 `challenge_present` 后只尝试 jcap，不再调用保管工具；通过后必须确认验证文案消失且进入真实业务页面，才返回已认证。
6. **京东物流守卫**：只在已尝试登录后出现 jcap DOM 时尝试一次；初始登录页已有验证仍失败关闭。

## 检查

- 本次新增/补充测试全部通过：
  - 天猫适配器 4 项：没有调试端口返回 not_found；只解析最新 Python runner 的短 JSON，异常时失败关闭；只有保管工具明确报 challenge_present 才尝试滑块；提交后滑块通过不再调用保管工具。
  - 天猫提前续登 5 项、阿里妈妈登录 5 项、保存密码登录/窗口/每日任务执行器/页面回调等原有测试通过。
  - 京东模块与门禁 15 项：拼图轨迹、位移换算、一次通过、识别不可信/y 不对不拖、失败刷新重试与两次失败、not_found；图标缩放点击、定位失败不点、失败刷新重试与两次失败；先拼图后图标；`hasJdCaptcha`；登录门禁 challenge 后通过、失败/非 jcap 转人工、提交后未确认但出现 jcap 时尝试一次；Python worker 样例图测试。
- 合并运行天猫与京东相关测试共 175 项：171 通过、4 跳过、0 失败。
- 单独运行 `tests/jd-login-page.test.ts` 7 项通过（其中真实浏览器用例较慢，约 64 秒）。
- 修改/新增 TypeScript 文件 ESLint 退出码 0；本次修改文件没有新增类型错误（以过滤后的 `tsc --noEmit` 输出核对）。
- Python worker 在隔离临时 venv（Python 3.12 + patchright 1.62.3 + ddddocr 1.6.1）验证：
  - 随包 `sample_main.jpg/sample_tip.jpg` 图标定位：`x=192.5, y=12, score=0.9769`。
  - 随包 `sample_bird_main.png/sample_bird_tip.png`：`x=48.5, y=38, score=0.9613`。
  - 合成拼图 `slide_match`：`x0=150, y0=0`。
- 本机 Chrome 无头模式、完全本地合成页面端到端验证：
  - 天猫：最新 `slider_assist.py` 经 `tmall_slider_runner.py` + Node 适配器，在本地合成页面一次通过（`attempts=1`，页面显示「验证通过」，把手到最右端 276px），运行后原 Chrome 页面仍存活。
  - 京东拼图：真实 DOM + 真实鼠标拖动 + Python `ddddocr`，一次通过，页面显示「验证成功」。
  - 京东图标：真实 DOM + 真实鼠标点击 + Python U2NetP/OpenCV，一次通过，页面显示「验证成功」。
- 未访问真实天猫/京东登录页，未操作任何店铺浏览器、Cookie、账号或密码；未运行真实店铺登录/续登/推广/物流任务。

## 已知边界与风险

- 天猫只处理「向右滑动验证」全文滑块；京东只处理 jcap 拖拽拼图与图标点选；短信、扫码、旋转、其他滑块/点选等仍转人工。
- 原天猫包 README 明确说明：真实天猫登录成功场景尚未验证通过，原仓库真实 punish 页两次尝试被拒；本地假滑块用例全绿不代表平台一定放行。本次同样未在真实店铺验证。
- 京东只验证了随包样例图和本地合成页面，未在真实京东登录页验证；真实平台是否放行需上线后观察。
- 滑块/拼图/图标通过后仍以真实业务页面和店铺/账号身份为准；未进入业务页面仍转人工，不会继续业务点击。
- 保管工具报 `challenge_present` 后不再二次调用保管工具；若滑块/拼图实际出现在凭据提交之前且保管工具因此未提交，本次只清除验证，不重新提交密码，任务仍转人工。
- 天猫最新滑块依赖本地 Python 与 `patchright` 连接店铺 Chrome；京东图像识别依赖本地 Python 与 `ddddocr`。若运行环境缺少依赖或 runner/worker 超时，按验证未通过转人工，不会绕过。

## 上线影响与执行结果

- 改动范围：`tools/`、`backend/requirements.txt`、`tests/`、`docs/`；无前端、无 Django 业务代码、无迁移、无 npm 依赖变化。
- 依赖变化：`backend/requirements.txt` 新增 `patchright==1.62.3` 与 `ddddocr==1.6.1`。按 Mac 发布脚本范围规则，`backend/requirements*` 会触发 Python 依赖更新并重启全部 Django 服务；同时 `tools/` 改动需要重启 5791 自动导入辅助服务（需空闲）。发布时会在运行副本 venv 安装 patchright（greenlet、pyee 等）与 ddddocr 及其依赖（onnxruntime、opencv-python、numpy、Pillow），体积较大；patchright 仅用于 CDP 连接，不需要下载浏览器。
- 新增约 4.6 MB 的 `u2netp.onnx` 模型二进制；来源与 Apache-2.0 许可见 `tools/slider_vision/jd_icon_assets/README.md`。
- 已执行：合并并推送 `origin/main`、前移本机外层仓库 `main`、执行 `mac_publish.py publish`、重启 Django/钉钉进程/5791 辅助服务、在运行副本 venv 安装依赖。
- 发布回执：`status=deployed_and_ready`，`commit=f3735a6097070680fc97ee2c4f3cb539dd4e8e9e`，`publishedAt=2026-12-27T00:49:46+08:00`，`syncedFilesCount=33`，`restarted=["django","dingtalk_if_enabled","helper_5791"]`，`restartSkipped=[]`。
- 运行副本 venv 已安装 `patchright==1.62.3`、`ddddocr==1.6.1` 及 onnxruntime/opencv-python/numpy/Pillow；5791 辅助服务健康检查 `ok=true, stage=ready, busy=false`。
