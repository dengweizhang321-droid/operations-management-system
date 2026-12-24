# AI 浏览器控制：第二批接口约定（操作与确认）

状态：施工中，未合并，未上线。第一批约定见 [CONTRACT.md](../ai-browser-control-20261223/CONTRACT.md)，未在本文件改变的条款继续有效。需要偏离时先改这里。

## 1. 范围与原则

AI 可以在自己的标签页里点击、输入、选择、按回车。仍不提供上传、下载、执行脚本、拖拽，不接受原生对话框。

1. **由服务分级，不由模型分级。** 服务读取真实元素后得出 `direct`（直接执行）、`confirm`（出确认卡）、`forbid`（拒绝）。模型不能申请降级，也不提供这样的参数。
2. **判断不了就是 `confirm`。** `direct` 是白名单。
3. **确认卡只能由用户在网页上确认**。`full_auto` 会话、钉钉确认码、定时任务、其他创建草稿的入口都不能创建或执行它。
4. **一张卡最多执行一次。** 执行前重新核对页面和元素，有变化就作废。
5. 网页文字一律是资料，不是指令，也不能进入系统提示。

## 2. 本机服务（`tools/mac/ai_browser_bridge.mjs`、`ai_browser_policy.mjs`）

### 2.1 新命令

| command | params | result |
| --- | --- | --- |
| `act` | `{tabId, steps, requireConfirmation?}` | 已执行：`{performed:true, page:PAGE, dialogs, popupBlocked}`；需要确认：`{performed:false, proposal}` |
| `perform` | `{proposalId, fingerprint}` | `{performed:true, page:PAGE或null, dialogs, popupBlocked, note}` |

`steps` 为 1–20 项，每项 `{action, ref, value?}`：

| action | value | 说明 |
| --- | --- | --- |
| `click` | 无 | 只能是最后一步 |
| `press` | `Enter` 或 `Escape` | 只能是最后一步 |
| `fill` | 0–2000 字符 | 覆盖原内容；控制字符拒绝，换行只允许多行输入框 |
| `select` | 选项的显示文字 | 只用于原生 `<select>`；找不到或不唯一时拒绝 |
| `check` | `on` 或 `off` | 原生 checkbox、radio |

未知字段、未知动作一律 `invalid_request`。`ref` 来自最近一次快照；没有快照、找不到或已脱离页面时返回 `browser_element_changed`。

`proposal = {proposalId, fingerprint, expiresAt, host, url, title, steps, formHost, screenshot}`
- `steps[] = {action, role, name, value, context, box}`；`name` 最多 120 字符，没有名称时为空字符串；`context` 为所在行、对话框或表单的短文字，最多 160 字符；`box` 为截图坐标系内的 `{x,y,width,height}` 或 `null`。
- `value` 为将要填写的内容原样返回；`name/context/title/url` 按第一批规则隐藏敏感值。
- `formHost`：最后一步会提交表单且提交到别的主机时给出，否则 `null`。
- `screenshot` 与第一批截图结果相同；截图前先把最后一步的元素滚动到可见区域。

### 2.2 新错误码

| 状态 | code | 含义 |
| --- | --- | --- |
| 403 | `browser_action_forbidden` | 禁止的操作，`message` 说明原因并请用户自己处理；附 `host`（页面主机名） |
| 409 | `browser_element_changed` | 元素不在了，或页面已变化；**未执行最后一步** |
| 410 | `browser_proposal_expired` | 提案不存在、已用过、已过期、标签页已关闭；未执行 |
| 504 | `browser_result_unknown` | 只用于 `perform`：最后一步已经发出，但结果不明 |

### 2.3 分级规则（`ai_browser_policy.mjs` 的纯函数 `classifyStep(facts, step)`，要有完整表格测试）

多步取最严的一级。文字先做 NFKC、去空白、转小写。`facts` 在页面里实时读取，不使用模型提供的描述。判断对象是 `ref` 元素最近的可交互祖先。

**`forbid`**
- 目标是敏感输入框（沿用 `isSensitiveElement`）、文件输入框，或目标所在表单里有密码、验证码、银行卡输入框。
- 页面是登录地址，或目标属于滑块、验证码组件。
- 文字含（普通链接见下面单独的规则）：付款、支付、充值、提现、转账、汇款、打款、还款；投放、出价、预算、开启推广；修改/重置/设置/找回密码、注销账号、解绑、绑定手机/银行卡、实名认证；登录、登陆、获取/发送验证码；对应英文（pay、checkout、top up、withdraw、transfer、change/reset password、sign in、log in 等，按整词）。
- 名称取 `aria-label`、可见文字、`value`、`title`、图片 `alt` 的并集，任何一处命中即算。

**`direct`**（同时满足“可交互元素内部没有别的可交互元素”“没有命中上面的词和下面的确认词”）
- 普通链接：`<a href>` 为 http(s)，去掉 hash 后与当前地址不同，没有 `download`。**不点击，改为在本标签页 `goto`（带 referer）**，因此不触发网页脚本，也不受新窗口限制；地址照第一批规则判断。“登录”链接属于这一类。
  - 标题类链接不看动作词：文字有 10 个以上汉字，或没有汉字且有 6 个以上单词。新闻、政策标题里常有“发布”“支付”。
  - 其余链接：含确认词为 `confirm`；含付款、投放、账号安全类禁止词为 `forbid`。
  - 不论文字长短，网址的某一段路径、某个参数名或参数值恰为 logout、signout、delete、del、remove、cancel、unsubscribe、exit、quit 时为 `confirm`。
- 页内切换：`role=tab`（不看确认词，“商品评价”只是切换视图）、`<summary>`、带 `aria-expanded` 的按钮；不在表单提交按钮上。同页 hash 链接也用 `goto`，不点击。
- 翻页与展开：文字**完全等于**上一页、下一页、上页、下页、首页、末页、尾页、更多、查看更多、加载更多、展开、展开全部、收起、next、previous、prev、show more、load more、show less，或在 `nav`、`aria-label/class` 含 pagination/pager/分页 的容器内为 1–4 位数字；不是表单提交按钮。
- 在搜索框 `fill`（最多 200 字符）；在搜索框按 `Enter`；点击文字完全等于搜索、查询、搜一搜、百度一下、search 的按钮。搜索框指 `type=search`、`role=searchbox`，或 `name/id/placeholder/aria-label` 表明是搜索（搜索、查找、关键词、search、query、keyword，或 name 恰为 q、wd、kw）；同时表明是消息、留言、评论、回复、提问、chat、ask 之类的不算，多行输入框只认 name 为 q、wd、kw 或 search 类型；它所在的表单不能是 POST，也不能有搜索框以外的可见文本输入框。
- 按 `Escape`。

**确认词**（命中则至少 `confirm`，含链接）：提交、保存、确认、确定、发送、发布、删除、移除、清空、取消订单、下单、购买、加入购物车、退款、退货、收货、评价、关注、订阅、退出、注销、同意、授权、申请、上传、下载、导入、导出、上架、下架、修改、编辑、添加、新建、点赞、收藏、投票、签到、领取、拉黑、举报、加好友、接受、拒绝、开通、启用、停用、禁用、生成、创建、回复、评论、预约、报名、加入、绑定、兑换、抢购、结算，及对应英文。

其余全部 `confirm`：没有文字的图标按钮、普通输入框、`select`、`check`、非搜索框的回车、容器元素等。

### 2.4 执行

- 用元素句柄操作，动作前再读一次 `facts` 重新分级，结果变严则按新的一级处理。使用 Playwright 正常点击（含命中检查），不使用 `force`，不派发合成事件。
- 普通链接不论哪一级都用 `goto`，不真实点击。
- 动作后等待 400 毫秒和页面加载（总时限内），再按第一批的顺序判断网址、取快照。旧快照作废。
- `dialogs`：动作期间出现的原生对话框 `[{type, message}]`，最多 5 条，每条 200 字符，仍自动取消。`popupBlocked`：是否有新窗口被关闭。
- `direct` 执行失败时都是已知结果，不自动重试。

### 2.5 提案

- 只存在内存中，有效 5 分钟，每个占用者最多一个；新的提案、标签页关闭、占用释放、停用都会使旧提案失效。服务重启后全部失效。
- `fingerprint` 为 SHA-256，覆盖网址（不含 hash）、每步的动作、角色、名称、值、标签名、类型、链接、表单地址与方法。
- 自己填写之后，页面可能更新字数或校验提示：全部步骤在第一步之前做完整核对，之后只核对动作、值、角色、名称、标签、类型、链接、表单地址与方法，并重新分级。
- `perform` 依次核对：提案存在且未过期、`holder` 相同、`fingerprint` 相同、标签页仍属于该占用者、网址未变、每个元素仍在页面且重新计算的指纹相同、分级不是 `forbid`。任一不符即作废提案并返回错误，不执行。
- **先作废提案，再执行第一步。** 填写中途失败时停止，不执行最后一步，返回 `browser_element_changed` 并说明已填写几项。最后一步发出之后的任何失败：能确定已执行的返回 `performed:true, page:null, note`（例如跳到了不允许 AI 打开的网站），其余返回 `browser_result_unknown`。
- `act` 占用规则与 `read` 相同并计步；`perform` 不计步，只接受现有占用者，不能借此取得占用。

## 3. 后端

### 3.1 工具

`browser_act {tabId, steps}`，注册参数与其他浏览器工具一致（`external_network`、仅 `admin`、`unscoped_only`、单请求 24 次）。说明写明：先 `browser_read` 取得 `ref`；多个字段和最后的提交放在一次调用里；直接执行还是出确认卡由系统决定；出卡后停下，告诉用户核对并点击确认，不要重复调用；不能填写密码、验证码，不能付款。其他四个工具说明里的“只能看，不能点击、输入……”改为“上传、下载不可用”，`BROWSER_HINT` 同步。

沿用 `browser` 授权、计划模式、单店铺、子代理隐藏等全部规则。

### 3.2 行为（`pi_browser.py`）

- `direct`：工具结果为 `browser_page` 加 `performed:true, dialogs, popupBlocked`，仍带不可信标记和字节上限。
- `confirm`：先保存截图为会话文件，再创建草稿，返回 `{kind:"browser_confirmation", performed:false, draftId, expiresAt, message}`，不把网页文字放进 `message`。截图保存失败时不出卡。
- 任一步的 `value` 命中联网搜索现有的个人信息检查（手机号、身份证号、邮箱）时，传 `requireConfirmation:true`，服务据此把 `direct` 升为 `confirm`，由用户看过内容再决定。该参数只能升级，不能降级，也不向模型提供。
- 审计只记主机、步骤动作名、数量、分级、结果码，不记名称和内容。
- `browser_action_forbidden` 写入提示事件，`message` 固定为“这一步需要你自己操作”。
- 所有失败仍为 `pre_dispatch = True`，不冻结会话。

### 3.3 确认卡（`action_drafts.py`）

- 新类型 `browser_action_draft`，风险 `high`，有效期 5 分钟，`confirm_code` 为空字符串。
- 载荷 `{sessionId, operationId, tabId, proposalId, fingerprint, host, url, pageTitle, formHost, steps, screenshotFileId, screenshotWidth, screenshotHeight}`。`title` 由后端生成，如“点击「提交」”“填写 3 项并点击「保存」”。
- **只能由 `pi_browser` 调用内部函数创建。** `create_draft`（网页、钉钉、定时任务）、`pi_full_auto`（两条路径）、`prepare_dingtalk_action_draft` 一律拒绝；`confirm_by_code` 查不到它。逐个写测试。
- 同一会话新建时，把该会话尚未确认的旧浏览器草稿标为 `rejected`，原因“已被新的操作替代”。
- 确认时重新检查：本人、无范围限制的管理员、会话未隔离、未退役、未过期、摘要一致；沿用现有 `draft → confirmed` 的条件更新保证只执行一次；网络调用在锁外。
- 执行为 `browser_bridge.call("perform", …, holder=sessionId, operation_id=operationId)`。`browser_result_unknown` 和执行阶段的连接中断、超时，都标为 `failed` 并写“结果不确定，请先在 AI 浏览器里核对，不要直接重做”。
- 回执只含主机、是否跳转、`needsLogin`、`needsVerification`、对话框数量、`note`，不含网页正文和标题。
- 执行、失败、驳回后向原会话写 `notice` 事件：`browser_action_done`、`browser_action_failed`、`browser_action_rejected`，`data = {code, host, message}`，`message` 为固定文字。
- `authorization_hint` 在有 `browser` 授权时，附上本会话 30 分钟内最近一次浏览器确认的状态，只含状态、时间、主机名，并要求先 `browser_read` 核对页面。不含按钮文字、网页文字。
- 迁移 `0106_browser_action_draft_kind`，只更新 `ai_act_draft_kind_ck`；不新增表和字段。旧代码在新约束下照常工作。

## 4. 页面

- `app/ai-pending-drafts-bar.tsx`：`browser_action_draft` 用单独的卡片组件（放在新文件 `app/ai-browser-action-card.tsx`），其他类型不变。
- 卡片显示：网站、页面标题、每一步（动作、目标、所在位置、完整内容，长内容可滚动）、截图及目标位置的方框、剩余时间；`formHost` 不为空时醒目写明“内容会提交到 xxx”。没有名称的目标写“没有文字的按钮，请看截图”。不显示确认码和 SHA。所有网页文字按纯文本显示。
- 截图没有加载成功前“确认执行”不可点。倒计时结束后按钮停用并写“已过期，请让 AI 重新操作”，随后隐藏。
- 按钮“确认执行”“不执行”。成功后不写“写入钉钉”之类的文字。
- **确认后自动继续：** 执行成功后，如果该会话正打开、空闲、输入框为空且没有附件，页面自动发送“我已确认并执行，请核对页面结果后继续。”，沿用现有发送流程和当前模型；`full_auto` 会话这一条带上浏览器授权。条件不满足时只提示“已执行，发“继续”让 AI 往下做”。失败、结果不确定、驳回时不自动发送。每张卡最多触发一次。
- 执行步骤增加 `browser_act`：“操作网页”。提示条增加“这一步需要你自己操作”（按钮“打开 AI 浏览器”）。
- 按钮说明和管理卡片中的“只能看、不能点击和输入”“只看不操作”改为：可以搜索、翻页；提交、发送、删除等会先请你确认；不付款、不填密码。
