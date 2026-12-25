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
