# 第五步 5-1：权限里加店铺

2026-12-26。分支 `codex/lean-step5-shop-scope`，基于 `origin/main` 的 `d93dc9ee`。未合并、未发布。

长期约定见 [鉴权、敏感数据与AI工具](../规范/安全与AI工具.md)。本文只记本次范围、上线影响和回退。

## 做了什么

- 账号范围多了第三种形状：`scope.stores`。新表 `access_control_staff_profiles` 存岗位、可看页面、能否看成本。
- 店铺账号默认什么都打不开。本次没有任何接口对它放开。
- 权限接口（`POST`、`PUT /api/access-control/users`）可带 `scope.stores`、`jobLabel`、`pages`、`canViewCost`。页面还没改。
- 现有权限页不认识店铺，保存店铺账号时三项范围是空的；后端保留原绑定，所以在现有页面上停用账号、改名称不会清掉店铺。填仓库、渠道、平台或打开“不限制”都会被拒绝，停用状态下也一样。
- 解除绑定要在权限接口里明确带 `unbindStores: true`，同一请求里账号必须是停用状态，且不能改成“不限制”。现有权限页发不出这个请求。
- 改绑时账号版本加 1 并写权限审计，下一次请求生效。会话撤销随登录功能（5-2B）做。
- 设计里“只验签、不解析身份”的函数只给会话接口用，留到 5-2B。

## 上线影响

- 含迁移 `access_control 0002`：只加一张表并给权限读写角色授权。
- 后端改动重启全部 Django 服务；`lib/` 改动重启 Worker。
- 没有店铺账号时，现有账号的身份、签名内容和页面都不变。

## 回退

旧代码读不懂带 `stores` 的范围，健康检查也不接受未知表上的授权，按顺序做：

1. 还没有建过店铺账号：跳到第 3 步。
2. 解除每个店铺账号的绑定并停用，平台填“已停用”。这样即使有人在旧版上误点“启用”，账号也对不上任何平台。现有权限页做不了，在本机打开权限页，在浏览器控制台运行下面这段；每个账号应返回 200：

   ```js
   const { items } = await (await fetch("/api/access-control/users?pageSize=100")).json();
   for (const user of items.filter((row) => row.scope?.stores)) {
     const response = await fetch("/api/access-control/users/" + encodeURIComponent(user.email), {
       method: "PUT",
       headers: { "content-type": "application/json" },
       body: JSON.stringify({
         displayName: user.displayName, role: user.role, status: "disabled", unbindStores: true,
         scope: { warehouses: [], channels: [], platforms: ["已停用"] },
         expectedVersion: user.version, reason: "回退前解除店铺绑定",
       }),
     });
     console.log(user.email, response.status, await response.text());
   }
   ```

   5-1B 上线后，也可以在权限设置页用“解除店铺绑定”逐个解除。页面提交的三项范围是空的，下面的脚本会把平台填成“已停用”；两种结果旧代码都看不到任何数据，但空范围的账号在旧版上不带这层标记。回退时脚本保留可用；已经在页面上解除的账号不会再被脚本选中，不用重做。

3. 对 `teruisi_access_control_reader`、`teruisi_access_control_writer` 执行 `REVOKE ALL ON access_control_staff_profiles`。
4. 按正常发布入口发布回退提交。表可以留着。

以上都是生产操作，须另有授权。

## 已知事项

- 分支 `codex/dev-board`（未合并）也用了 `access_control 0002`。后合并的一方要改号并改依赖。
- 备份是整库 `pg_dump`，新表自动包含。`tools/postgres-consistent-backup.py` 的必备表清单没改（该文件有摘要绑定）。
- Windows 的 `tools/django-access-control.ps1` 没改（已停用）。

## 检查结果

与未改动的 `d93dc9ee` 副本对照。

- 权限测试：`access_control` 34 个通过，`tests/store-scope-permissions.test.ts` 7 个通过。后者已进 CI 清单；CI 用 Node 22.13，本机只有 Node 24，未在 22.13 上实跑。
- 改绑并发：临时 PostgreSQL 上一个进程反复改绑、四个进程同时读，约 4.9 万次读取没有混合；改前的代码约 14% 混合。
- 迁移：`makemigrations --check` 无差异；在临时 PostgreSQL 上执行 `0001`、`0002`，读写两个角色的授权通过健康检查里的权限核对（旧表授权在临时库里手工补齐）。临时库上的全量迁移停在与本次无关的 `ai_assistant 0038`（需要受保护预置角色）。
- `vinext build` 通过；改动文件的 ESLint 通过。
- 后端按 app 分别测试：除本次新增用例外，失败用例名与基线一致。`products` 在两边都建库失败。
- 前端 `tests/*.test.ts`：4944 个，345 个失败、16 个取消，失败名与基线一致。`release-acceptance-closeout.test.ts` 在两边都卡住，手动结束。
- `tsc`（171 个错误）、`check-django-production-boundary.mjs`（退出 1）与基线一致。

店铺账号遍历测试不含两类入口：不带身份的健康探针，以及用自己凭据的入口（`/mcp`、标注 worker、AI webhook、内部 AI 入口、Pi 网关）。内部 AI 入口另有一条测试，确认签名正确的店铺身份会被拒绝。其余入口没有一个返回成功；网页端每个入口都至少有一次请求走到身份检查。

## 反审第 1 轮（2026-12-26）

6 条意见都已修改，编号沿用反审：5-1-1 现有权限页不能放大店铺账号；5-1-2 账号和员工资料一条查询取齐；5-1-3 过滤说明；5-1-4 回退步骤；5-1-5 进 CI；5-1-6 遍历空档。对照和全量结果是改前那一版的；改后只复跑了权限测试、类型与代码检查、构建和文档引用检查。

复查时追加 5-1-7：绑店账号停用时也不能改成“不限制”或其他范围，解除绑定须明确提交。上面第 1 轮的 5-1-1、5-1-4 做法以本条为准。解除绑定并停用之后，它就是一个普通账号，管理员可以再另行修改。

## 5-1B 权限设置页（2026-12-26）

分支 `codex/lean-step5-permission-page`，从 5-1 定版 `8cb2c05f` 建出并合入 `origin/main` 的 `161efc2a`。未合并、未发布，没有新迁移。上面“做了什么”里关于现有权限页的两条是 5-1 当时的情况，本节之后页面已认识店铺，也能发出解除绑定。

- “权限管理”改名“权限设置”（菜单、页签、系统参数左侧菜单），`permissions` 标识和网址不变。
- 页面分三段：账号与权限、登录与访问（后续开放，只占位）、权限审计（可按账号筛选，写明改了什么）。
- 账号可选“只看指定店铺”，设页面、岗位、成本开关；页面授权和成本开关要等对应页面和钉钉登录上线才生效。
- 后端新增一条规则：岗位是推广或客服时拒绝开成本，按保存后的结果判断。
- 新接口 `GET /api/access-control/stores`，只读，仅无限制管理员。
- 上线影响：前端改动重启 Worker，后端改动重启 Django；不执行迁移，不更新依赖。

检查：`access_control` 38 个通过；`tests/access-form.test.ts`、`tests/store-scope-permissions.test.ts`、`tests/permission-settings-name.test.ts` 通过。`vinext build`、改动文件 ESLint 通过，`tsc` 错误数 171 与基线一致。页面用真实组件加假数据在无界面 Chrome 里走了 29 项操作（含解除绑定取消不发请求、确认只发一次），都符合；没有连真实后端，也没在完整系统里打开过。

### 反审后修改（2026-12-26）

合入 `origin/main` 的 `4b08b83d`。反审编号 5-1B-1（必须改）：点过“只看指定店铺”再点回来，角色不再变成查看者。建议 5-1B-2 至 5-1B-5：没改过的平台、渠道、仓库原样提交；店铺名单读取失败只影响选店并可重试，审计里的“刷新”同时重读账号；只有版本冲突才提示刷新账号；换店时成本设置保留。页面布局未改。

补一条权限漏洞：用户新增和修改的请求漏传 `scope` 时，原来会当成 `null`，也就是不限范围。现在缺这个键直接拒绝（400，不写审计），明确传 `null` 才不限范围。页面和演练脚本本来就带这个键。这个问题 `main` 上现有版本同样存在。

### 全套对照（2026-12-26 13:36–14:37，持共享锁）

分支 `11e34fc5` 对照 `origin/main` 的 `4b08b83d`，没有新增失败。

- 两边 `vinext build` 通过。
- 前端 `tests/*.test.ts`：分支 4934 个、主线 4912 个，各失败 338、取消 16，失败名称一致；多出的 22 个全过。`release-acceptance-closeout.test.ts` 两边都会卡住，未纳入。
- 后端按 app 分别跑了 17 个，两边失败一致。`ai_assistant`、`workflow` 的文字差异只来自内存地址和 `frozenset` 遍历顺序；`products` 两边都在建测试库时失败。
- `0f82ad09` 之后补跑：`access_control` 39 个通过；权限相关前端测试 35 个中 34 个通过，剩下 1 个在主线上同样失败。
