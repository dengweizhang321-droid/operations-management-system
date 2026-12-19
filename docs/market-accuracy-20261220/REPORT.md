# 市场 SKU 标注第四批：准确率验证与分类自动生效

状态：2026-12-20 用户授权开发。未合并、未上线，没有确认样本，没有开启任何类目。基于第三批分支 `codex/market-review-queues`，须在前三批之后合并。

## 改动

规则见[前端与性能](../规范/前端与性能.md)。

- `backend/market/annotation_validation.py`（新增）：抽取待确认图片、保存样本、运行验证、计算准确率和启用门槛。原来点击“冻结抽样测试”直接报 409，现已接通。
- `backend/market/annotation_auto_classify.py`（新增）：达标类目的分类自动生效、自动暂停和驳回撤回。在识别任务全部处理完时统一写一次，不逐条刷新缓存。
- `app/market-validation-samples.tsx`（新增）、`app/market-annotation-view.tsx`：确认样本、运行验证、查看准确率与错例、按类目开关自动生效。
- `app/api/market/annotations/route.ts`：`run_validation_next` 逐条领取、识别、回报；供应商限流时暂停，不计入失败次数。
- `tools/market-review-maintenance.ts`：`prompts --apply` 启用时带管理员放行原因，因为首次启用时还没有样本。

没有改数据库结构，没有新增依赖。复用已有的三张验证表和 `market_master_mapping_rules`。

## 检查

- 市场后端测试没有新增失败；新增 4 项，覆盖启用门槛、限流、90% 门槛、只填空白、驳回撤回和换提示词后暂停。
- 相关前端测试 176 项：3 项失败，在改动前同样失败。改动文件没有类型或 ESLint 错误。
- 用真实组件和演示数据在 Chrome 中点过保存样本、运行验证和开启自动生效，没有脚本错误。没有调用真实模型。

## 使用顺序

前三批上线、新提示词启用之后：每个类目确认 50 条样本（7 个类目共 350 条）→ 运行验证（每个类目 50 次模型调用）→ 达到 90% 的类目再决定是否开启。

关闭开关只停止以后的自动生效。已写入的用 `market-review-maintenance.ts backfill --revert <审计 ID>` 整批撤回。

## 上线影响

改动网页、市场 Django 服务和工具，无迁移。
