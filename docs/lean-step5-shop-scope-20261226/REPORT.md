# 第五步 5-1：权限里加店铺

2026-12-26。分支 `codex/lean-step5-shop-scope`，基于 `origin/main` 的 `d93dc9ee`。未合并、未发布。

长期约定见 [鉴权、敏感数据与AI工具](../规范/安全与AI工具.md)。本文只记本次范围、上线影响和回退。

## 做了什么

- 账号范围多了第三种形状：`scope.stores`。新表 `access_control_staff_profiles` 存岗位、可看页面、能否看成本。
- 店铺账号默认什么都打不开。本次没有任何接口对它放开。
- 权限接口（`POST`、`PUT /api/access-control/users`）可带 `scope.stores`、`jobLabel`、`pages`、`canViewCost`。页面还没改。
- 现有权限页不认识店铺，保存店铺账号时三项范围是空的；后端保留原绑定，所以在现有页面上停用账号、改名称不会清掉店铺。账号启用时，填仓库、渠道、平台或打开“不限制”都会被拒绝，只有停用状态才能改成其他范围。
- 改绑时账号版本加 1 并写权限审计，下一次请求生效。会话撤销随登录功能（5-2B）做。
- 设计里“只验签、不解析身份”的函数只给会话接口用，留到 5-2B。

## 上线影响

- 含迁移 `access_control 0002`：只加一张表并给权限读写角色授权。
- 后端改动重启全部 Django 服务；`lib/` 改动重启 Worker。
- 没有店铺账号时，现有账号的身份、签名内容和页面都不变。

## 回退

旧代码读不懂带 `stores` 的范围，健康检查也不接受未知表上的授权，按顺序做：

1. 还没有建过店铺账号：跳到第 3 步。
2. 在现有权限页把每个店铺账号设为“停用”，并在“允许平台”里填“已停用”（“不限制数据范围”保持关闭）。这样即使有人在旧版上误点“启用”，账号也对不上任何平台。
3. 对 `teruisi_access_control_reader`、`teruisi_access_control_writer` 执行 `REVOKE ALL ON access_control_staff_profiles`。
4. 按正常发布入口发布回退提交。表可以留着。

以上都是生产操作，须另有授权。

## 已知事项

- 分支 `codex/dev-board`（未合并）也用了 `access_control 0002`。后合并的一方要改号并改依赖。
- 备份是整库 `pg_dump`，新表自动包含。`tools/postgres-consistent-backup.py` 的必备表清单没改（该文件有摘要绑定）。
- Windows 的 `tools/django-access-control.ps1` 没改（已停用）。

## 检查结果

与未改动的 `d93dc9ee` 副本对照。

- 权限测试：`access_control` 32 个通过，`tests/store-scope-permissions.test.ts` 6 个通过。
- 迁移：`makemigrations --check` 无差异；在临时 PostgreSQL 上执行 `0001`、`0002`，读写两个角色的授权通过健康检查里的权限核对（旧表授权在临时库里手工补齐）。临时库上的全量迁移停在与本次无关的 `ai_assistant 0038`（需要受保护预置角色）。
- `vinext build` 通过；改动文件的 ESLint 通过。
- 后端按 app 分别测试：除本次新增用例外，失败用例名与基线一致。`products` 在两边都建库失败。
- 前端 `tests/*.test.ts`：4944 个，345 个失败、16 个取消，失败名与基线一致。`release-acceptance-closeout.test.ts` 在两边都卡住，手动结束。
- `tsc`（171 个错误）、`check-django-production-boundary.mjs`（退出 1）与基线一致。

店铺账号遍历测试不含两类入口：不带身份的健康探针，以及用自己凭据的入口（`/mcp`、标注 worker、AI webhook、Pi 网关）。其余入口没有一个返回成功，拒绝状态是 403，个别是 404 或 405。
