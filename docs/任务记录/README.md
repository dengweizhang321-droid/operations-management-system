# 任务记录目录

[开发看板自动开卡](../dev-board/dev-board/plan.md)

[Codex 第九、十批对话交付](../codex-experience-20261215/README.md)

[Codex 第七、八批对话修复与交付验收](../codex-closeout-20261215/README.md)

[Codex 第五、六阶段数据交接与分析展示审计](../codex-analysis-20261215/README.md)

[Codex 第四批文件预览、看板导出与版本对比](../codex-preview-20261215/README.md)

[Codex 第三批对话与文件基础设施](../codex-files-20261215/README.md)

[Codex 第二批对话与文件历史](../codex-dialog-20261215/README.md)

[Mac 智能体执行网关与启动检查](../mac-pi-gateway-20261214/README.md)

[Mac 钉钉周报登录续期与账号核对](../mac-dws-renewal-20261214/README.md)

[AI 助理功能回归与修复](../ai-chat-regression-20261214/README.md)

[纯 Mac 切换与逐环节反审](../mac-cutover-20261214/README.md) · [离线页面](../mac-cutover-20261214/preview.html)

[Mac 市场标注请求排队排查](../mac-followup-20261214/README.md)

[Mac 运行栈脚本迁入仓库](../mac-stack-in-repo-20261212/README.md)（`tools/mac/stack`；已合并 `ec8a1c5`，2026-12-12 已切换上线，旧脚本待退役）

[macOS 工作流浏览器弹窗排查](../mac-workflow-browser-20261211/README.md)

本轮方案：[工作流手动闭合盘点与方案](../manual-closure-audit-20261117/README.md)（只读盘点，17 条启用工作流逐条列出；推荐统一受控闭合外壳，零效果场景保持自动；未实现）。

[AI 隔离功能验证](../ai-isolated-functional-20261108/REPORT.md) · [离线 HTML](../ai-isolated-functional-20261108/REPORT.html) · [验收矩阵](../ai-isolated-functional-20261108/MATRIX.md)（已测代表场景通过，完整登录/日报及真实账户、外发未验；未合并、未上线）。

[AI 原生 Windows 控制链隔离证明](../ai-native-control-isolation-20261108/REPORT.md) · [离线 HTML](../ai-native-control-isolation-20261108/REPORT.html) · [原生与 G02 独审](../ai-native-control-isolation-20261108/REVIEW-NATIVE-G02.md)（两轮原生启停与 G02 通过，未合并、未上线）。

[AI 三批整合与隔离真实启动](../ai-repair-integration-20261108/REPORT.md) · [离线 HTML](../ai-repair-integration-20261108/REPORT.html) · [最终独立反审](../ai-repair-integration-20261108/REVIEW-FINAL.md)（开发候选，原生冷启动缺口保留，未合并、未上线）。

[AI 修复第一批开发与逐项 Astra 反审](../ai-repair-batch1-20261107/REPORT.md) · [小任务状态](../ai-repair-batch1-20261107/STATUS.md) · [批次交接](../ai-repair-batch1-20261107/HANDOFF.md)

本轮候选：[Runner 升级 WAL 通用修复](../pi-upgrade-wal-fix-20261107/REPORT.md) · [逐项 Astra 反审](../pi-upgrade-wal-fix-20261107/REVIEW.md)（独立真实升级对照；未合并、未采用、未上线）。

[AI 助理与 Claude 全部合并交接](../ai-finish-merge-20261107/REPORT.md)

[AI 助理剩余工作交接](../ai-finish-20261107/REPORT.md)

本轮候选：[Pi 有界上下文恢复清单](../ai-context-resume-20261107/REPORT.md)（P3-C；原 compact 身份、原证据分页与安全点；未合并/上线）。

[AI 助理四项任务交接](../ai-skill-handoff-20261107/REPORT.md) · [调度存储字节边界复核](../schedule-storage-bounds-20261107/REPORT.md)

本轮候选：[Skill 步骤工具登记校验](../skill-step-toolname-20261107/REPORT.md)（保存时校验，兼容旧候选读取；未合并/上线）。

本轮候选：[unittest 测试类重复收集修复](../test-loader-collection-20261106/REPORT.md)（28 模块，原唯一测试 ID 全保留，未合并/上线）。

本轮候选：[客服消息条数超限改警告](../customer-service-message-warning-20261105/REPORT.md) · [独立反审](../customer-service-message-warning-20261105/REVIEW.md)（Worker 与 Django 配套修改，无迁移，未合并/上线）。

本轮候选：[京东客服闭合既有红测试修复](../jd-cs-close-red-tests-20261105/REPORT.md) · [双独立反审](../jd-cs-close-red-tests-20261105/REVIEW.md)（既有20/20，指定五套49/49，完整类型检查零新增；未合并/上线）。

本轮候选：[京东客服人工闭合安全诊断](../jd-cs-close-diagnostics-20261105/REPORT.md) · [双独立反审](../jd-cs-close-diagnostics-20261105/REVIEW.md)（未合并/上线，保留来源计数判据）。

本轮候选：[Ready 503稳定性修复](../readiness-stability-20261103/REPORT.md) · [实现反审](../readiness-stability-20261103/REVIEW.md) · [固定兼容检查](../readiness-stability-20261103/COMPATIBILITY.md)（未合并/采用，程序与隔离兼容检查通过）。

本轮：[自动导入 E1—E6 统一施工交付](../autoimport-workflow-unification-20261029/统一施工交付-20261103.md) · [独立反审](../autoimport-workflow-unification-20261029/统一反审-20261103.md)（E1/E4/E5 与全部文档已合入 main；E2 巡检安装代码仍在分支，巡检未安装，现场采用另行执行）。

本轮候选：[规范入口与按任务阅读调整](../agent-guidance-streamline-20261102/REPORT.md)（未合并；含新旧授权对照与发布范围差异）。

历史记录（已停用）：[Windows Claude–Haiku–Codex 对接归档](../claude-haiku-bridge-20261031/README.md) · [原交付记录](../claude-haiku-bridge-20261031/REPORT.md)。

本轮补充：[规范瘦身与限定资格对照](../machine-cleanup-20261022/REPORT.md) · [独立审查](../machine-cleanup-20261022/REVIEW.md)。

一次开发、审查、候选准备、发布和生产采用的记录按任务目录保存。既有任务目录及其非 Markdown 证据保留原位，避免拆散 JSON、截图、清单和校验记录。以下目录按用途分类，不据目录名称推断生产状态。

返回 [文档首页](../README.md) · [逐篇文档目录](../文档目录.md)

[从已完成任务提炼 Skill 草稿](../skill-distillation-20261107/REPORT.md) · [提炼入口与候选审核](../skill-distill-ui-20261107/REPORT.md)

本轮候选：[Start 分项预算与接收器解耦](../start-timing-20261022/REPORT.md) · [独立审查](../start-timing-20261022/REVIEW.md) · [证据索引](../start-timing-20261022/EVIDENCE.md)。

本轮补充：[Runner升级精确对账与受限发布续接](../release-resume-20261021/REPORT.md) · [独立审查](../release-resume-20261021/REVIEW.md)。本轮补充：[全系统代码排查与安全清理](../system-code-audit-20261021/REPORT.md)。

## 运营事务

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `new-product-learning-receipts-20261016` | 2 | [手动学习操作回执与断线恢复](../new-product-learning-receipts-20261016/REPORT.md) · [交付与发布准备](../new-product-learning-receipts-20261016/DELIVERY.md) |

## AI助手

施工方案：[AI 助理任务、Skill 与自动工作流施工方案](../ai-assistant-capability-plan-20261028/PLAN.md) · [方案审查与交付记录](../ai-assistant-capability-plan-20261028/REVIEW.md) · [能力修复施工方案](../ai-assistant-capability-plan-20261028/FIXPLAN.md)（v2方案文档，未实施）。

能力补齐（2026-12-04，对照同事系统方案）：[AI 助理能力补齐施工方案](../ai-capability-gap-plan-20261204/PLAN.md) · [Codex 第二引擎试点方案](../ai-capability-gap-plan-20261204/CODEX-PILOT.md)（实施状态见方案开头）。

统一施工入口：[AI 助理统一施工方案 v3.1](../ai-assistant-unified-plan-20261029/PLAN.md) · [审查与交付记录](../ai-assistant-unified-plan-20261029/REVIEW.md)（进度见方案正文）。

本轮补充：[Chat/Pi统一界面、能力接线与真实验收](../pi-unified-chat-20261020/REPORT.md)（未合并；真实投递验收按停止指令中止）。

本轮补充：[PiAgent三期功能验证与修复（未合并）](../piagent-phase3-verification-20261020/REPORT.md)。

本轮补充：[PiAgent二期完整工作环境](../pi-phase2-workspace-20261018/REPORT.md)。

本轮补充：[Pi 一期停止边界修复与整链验收](../pi-phase1-closeout-20261018/REPORT.md)。

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `ai-schedule-dns-and-turnover-20261028` | 1 | [广东仓库存监控定时任务修复](../ai-schedule-dns-and-turnover-20261028/README.md) |
| `ai-schedules-stability-20261015` | 4 | [AI定时任务稳定性与广东仓隔离试点](../ai-schedules-stability-20261015/REPORT.md) |
| `agnes-stream-compatibility-20261013` | 2 | [Agnes 流式统计尾帧兼容修复](../agnes-stream-compatibility-20261013/REPORT.md) |
| `ai-customer-inventory-chain-20261008` | 2 | [客服 AI、广东仓定时分析与京东四店链路监管](../ai-customer-inventory-chain-20261008/REPORT.md) |
| `ai-management-controls-20261013` | 3 | [AI 管理模型配置操作修复](../ai-management-controls-20261013/REPORT.md) |
| `ai-model-configuration-fix-20261011` | 3 | [AI 管理模型配置修复与参数评估](../ai-model-configuration-fix-20261011/REPORT.md) |
| `ai-release-blockers-20261013` | 3 | [AI 发布阻塞清理](../ai-release-blockers-20261013/REPORT.md) |
| `opencode-go-session-20261013` | 2 | [OpenCode Go 稳定会话头](../opencode-go-session-20261013/REPORT.md) |
| `opencode-go-user-agent-20261013` | 2 | [OpenCode Go 请求头修复](../opencode-go-user-agent-20261013/REPORT.md) |

## 发布与交付

[Catalog 基线检查精简交付](../catalog-baseline-lite-20261101/REPORT.md)。

本轮候选：[Django 受管应用树 SQLite 兜底修复](../django-managed-sqlite-20261029/REPORT.md)（待核阅，未采用）。

本轮补充：[PiBusiness/PiNative ACL 契约门禁](../schema-acl-gate-20261020/REPORT.md)（已合并，含发布范围计划）。

本轮补充：[发布流程可避免返工优化（候选）](../release-optimizations-20261020/REPORT.md)。

本轮补充：[四项优化与Pi三期组合上线](../combined-release-20261020/PRODUCTION.md) · [Pi152目录核对器修正与恢复](../pi152-finalize-recovery-20261020/REPORT.md)。

本轮补充：[发布等待四项定向优化](../release-contention-20261020/REPORT.md)。

本轮补充：[发布流程方案复审与优化建议](../release-process-rereview-20261020/REPORT.md)（审查及候选路线，未实施或上线）。

本轮补充：[结构准备准入与原 ece 请求终止资格](../release-schema-admission-20261018/REPORT.md)。

本轮补充：[发布链路维护前检查](../release-chain-preflight-20261018/REPORT.md)。

本轮补充：[发布兼容性前置与重复读取优化](../release-four-optimizations-20261018/REPORT.md)。

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `schema-acl-gate-20261020` | 5 | [PiBusiness/PiNative ACL 契约门禁](../schema-acl-gate-20261020/REPORT.md) |
| `release-optimizations-20261020` | 4 | [发布流程可避免返工优化（候选）](../release-optimizations-20261020/REPORT.md) |
| `manual-release-readiness-20261017` | 1 | [手动发布的准备状态提示修复](../manual-release-readiness-20261017/REPORT.md) |
| `manual-release-identity-20261017` | 1 | [手动发布与自动准备的实际子进程环境一致性](../manual-release-identity-20261017/REPORT.md) |
| `main-prebuild-notification-20261017` | 1 | [打包状态查看窗口与本地完成提醒](../main-prebuild-notification-20261017/REPORT.md) |
| `manual-main-startup-reconcile-20261017` | 1 | [原2f875fb0发布的启动项路径修复与有限续接](../manual-main-startup-reconcile-20261017/REPORT.md) |
| `manual-main-schema0016-20261017` | 1 | [京东监控0016结构迁移纳入手动main发布](../manual-main-schema0016-20261017/REPORT.md) |
| `market-progress-resume-20261015` | 5 | [市场进度状态、轻读与维护续接发布](../market-progress-resume-20261015/PRODUCTION.md) |
| `ai-schedules-release-20261015` | 4 | [AI定时任务与广东仓正式采用记录](../ai-schedules-release-20261015/PRODUCTION.md) |
| `abc-execution-timing-review-20261010` | 8 | [ABC 执行耗时合理性评估](../abc-execution-timing-review-20261010/REPORT.md) |
| `antigravity-release-audit-20261010` | 3 | [Antigravity 系统理解与 2026-10-09 上线耗时复核](../antigravity-release-audit-20261010/REPORT.md) |
| `combined-release-20261014` | 1 | [两项功能同时生产采用](../combined-release-20261014/REPORT.md) |
| `release-readiness-closeout-20261015` | 2 | [统一发布交付契约与就绪/收尾模板](../release-readiness-closeout-20261015/REPORT.md) |
| `release-acceptance-closeout` | 7 | [发布优化 B 交付报告](../release-acceptance-closeout/REPORT.md) |
| `release-c-preparation` | 8 | [稳定性排查与 C 准备阶段](../release-c-preparation/REPORT.md) |
| `release-customer-combined-20261009` | 3 | [发布提速与客服四店修复组合候选](../release-customer-combined-20261009/REPORT.md) |
| `release-customer-ps5-fix-20261009` | 5 | [发布批次 PS5 子进程环境与中文输出修复](../release-customer-ps5-fix-20261009/REPORT.md) |
| `release-fastpath-evidence` | 6 | [TERUISI 发布优化任务 C](../release-fastpath-evidence/REPORT.md) |
| `release-final-closeout-20261012` | 4 | [首次采用已完成：19项生产验收闭合](../release-final-closeout-20261012/FINAL_REPORT.md) |
| `release-first-adoption-targeted-20261011` | 29 | [发布策略调整与本轮首次采用](../release-first-adoption-targeted-20261011/REPORT.md) |
| `release-flow-simplification-20261013` | 2 | [发布交付流程简化](../release-flow-simplification-20261013/REPORT.md) |
| `release-high-impact-execution-20261010` | 9 | [高收益发布优化实施与候选检查](../release-high-impact-execution-20261010/REPORT.md) |
| `release-high-impact-plan-20261010` | 7 | [release-high-impact-plan-20261010](../release-high-impact-plan-20261010/AGY_ROUND1.md) |
| `release-integration-review` | 125 | [TERUISI 发布优化任务 D](../release-integration-review/README.md) |
| `release-maintenance-stop-route-20261012` | 5 | [Release StopWorker routing after full maintenance](../release-maintenance-stop-route-20261012/REPORT.md) |
| `release-no-data-adoption-20261011` | 20 | [无数据发布规则：首次采用准备与独立复审](../release-no-data-adoption-20261011/REPORT.md) |
| `release-no-data-policy-20261010` | 17 | [无数据影响发布策略实施交付](../release-no-data-policy-20261010/REPORT.md) |
| `release-no-data-production-20261011` | 28 | [精确首次采用执行记录](../release-no-data-production-20261011/PRODUCTION.md) |
| `release-pipeline-optimization-20261012` | 20 | [集成续做：故障定位、归因与最小补验](../release-pipeline-optimization-20261012/CONTINUATION-REPORT.md) |
| `release-plan-agent-discussion-20261010` | 7 | [release-plan-agent-discussion-20261010](../release-plan-agent-discussion-20261010/AGY_ROUND1.md) |
| `release-process-deadline` | 4 | [发布任务 A：进程完成协议与共同期限](../release-process-deadline/REPORT.md) |
| `release-site-blockers-20261011` | 22 | [现场引用阻断核查](../release-site-blockers-20261011/REPORT.md) |
| `release-three-optimizations-20261018` | 1 | [三项发布提速候选](../release-three-optimizations-20261018/REPORT.md) |
| `control-evidence-scan-20261018` | 1 | [Control 操作证据扫描阻断修复候选](../control-evidence-scan-20261018/REPORT.md) |
| `release-wait-optimization-20261008` | 3 | [发布确认后总等待提速：开发交付](../release-wait-optimization-20261008/REPORT.md) |

## 商品与库存

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `tmall-warehouse-monitor-20261017` | 6 | [天猫入仓监控与 n8n 导入](../tmall-warehouse-monitor-20261017/REPORT.md) · [独立审查](../tmall-warehouse-monitor-20261017/REVIEW.md) · [结构发布](../tmall-warehouse-monitor-20261017/schema-REPORT.md) |
| `jd-logistics-login-20261017` | 2 | [京东物流登录守护与失败诊断](../jd-logistics-login-20261017/REPORT.md) · [独立审查](../jd-logistics-login-20261017/review.md) |
| `jd-logistics-rerun-9851-20261017` | 2 | [9851精确闭合与9896完整重跑结果](../jd-logistics-rerun-9851-20261017/REPORT.md) · [独立复核](../jd-logistics-rerun-9851-20261017/review.md) |
| `jd-logistics-integration-20261015` | 6 | [京东物流四源接入与 POP / C仓监控](../jd-logistics-integration-20261015/REPORT.md) |
| `jd-logistics-layout-20261015` | 2 | [京东物流页面归属调整与HTML交付](../jd-logistics-layout-20261015/REPORT.md) |
| `jd-inbound-real-20261015` | 3 | [京东入仓三级菜单与真实文件HTML](../jd-inbound-real-20261015/REPORT.md)、[本地文件读取修复](../jd-inbound-real-20261015/file-protocol-fix.md) |
| `jd-monitor-compact-20261015` | 2 | [京东库存紧凑布局与补货周期](../jd-monitor-compact-20261015/REPORT.md) |
| `jd-monitor-hide-no-warehouse-20261017` | 1 | [隐藏无库存数值商品与范围合计](../jd-monitor-hide-no-warehouse-20261017/REPORT.md) |
| `jd-monitor-products-sales-20261017` | 1 | [单品添加取消监控与3日15日销量](../jd-monitor-products-sales-20261017/REPORT.md) |
| `jd-inventory-health-20261015` | 2 | [京东库存健康TAB与周转设置](../jd-inventory-health-20261015/REPORT.md) |
| `jd-manual-cycle-20261015` | 2 | [京东入仓监控手动周转周期](../jd-manual-cycle-20261015/REPORT.md) |
| `jd-pop-release-20261015` | 2 | [京东入仓监控首次正式发布](../jd-pop-release-20261015/REPORT.md) |
| `guangdong-plan-entry-20261006` | 2 | [广东入仓型号明细备货入口](../guangdong-plan-entry-20261006/REPORT.md) |
| `product-combo-details-20261014` | 2 | [商品经营类型、补充单品与组合装展开](../product-combo-details-20261014/REPORT.md) |
| `product-kind-filter-20261014` | 1 | [商品经营明细：单品／组合装筛选](../product-kind-filter-20261014/REPORT.md) |

## 客服与导入

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `customer-service-import-20261006` | 1 | [京东客服导入兼容修复与本次原文件导入](../customer-service-import-20261006/REPORT.md) |
| `customer-service-store-binding-20261009` | 1 | [客服手动导入四店身份统一](../customer-service-store-binding-20261009/REPORT.md) |
| `jd-customer-service-close-7482-20261013` | 1 | [洗碗机7482失败闭合与客服去重核查](../jd-customer-service-close-7482-20261013/REPORT.md) |
| `jd-customer-service-four-stores-20261008` | 3 | [京东客服工作流四店扩展](../jd-customer-service-four-stores-20261008/REPORT.md) |
| `jd-customer-service-identity-20261013` | 1 | [切肉机、厨电客服身份核验与失败闭合](../jd-customer-service-identity-20261013/REPORT.md) |

## 市场与交互

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `market-ai-round2-20261015` | 12 | [市场AI第二轮回执、无价复用与计划创建](../market-ai-round2-20261015/REPORT.md) |
| `market-ai-blockers-django-20261014` | 1 | [市场 AI 标注第一轮阻断修复：Django 子任务](../market-ai-blockers-django-20261014/REPORT.md) |
| `market-ai-blockers-integration-20261014` | 4 | [市场 AI 标注第一轮阻断修复](../market-ai-blockers-integration-20261014/REPORT.md) |
| `market-ai-blockers-vision-20261014` | 1 | [市场 AI 标注第一轮阻断修复：视觉适配子任务 B](../market-ai-blockers-vision-20261014/REPORT.md) |
| `market-annotation-chain-audit-20261014` | 1 | [市场图片识别全流程审查](../market-annotation-chain-audit-20261014/REPORT.md) |
| `market-annotation-priority-20261014` | 2 | [市场 AI 分类优先与持续补位](../market-annotation-priority-20261014/REPORT.md) |
| `priority-interactions-20261009` | 3 | [四项优先交互修复](../priority-interactions-20261009/REPORT.md) |
| `shared-filter-20261006` | 3 | [公共筛选与货品输入修复（2026-10-06，开发验证）](../shared-filter-20261006/REPORT.md) |
| `shared-filter-confirmation-20261007` | 1 | [筛选确认方式调整：2026-10-07，尚未上线](../shared-filter-confirmation-20261007/REPORT.md) |
| `shared-filter-layout-20261007` | 2 | [公共筛选自动加载时的跳动修复](../shared-filter-layout-20261007/REPORT.md) |

## 性能与Git核查

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `branch-adoption-audit-20261008` | 2 | [历史分支采纳与清理核验](../branch-adoption-audit-20261008/REPORT.md) |
| `performance-experience-audit-20261008` | 8 | [TERUISI 性能、流畅性与操作体验审查](../performance-experience-audit-20261008/REPORT.md) |
| `performance-review-20261008` | 1 | [TERUISI 运营管理系统性能、流畅性与操作体验审查报告](../performance-review-20261008/REPORT.md) |

## 自动化

本轮交付：[四条遗留链路闭合修复](../autoimport-stuck-plan-closure-20261102/REPORT.md) · [施工说明](../autoimport-stuck-plan-closure-20261102/施工说明.md) · [独立反审](../autoimport-stuck-plan-closure-20261102/REVIEW.md) · [同期主线整合](../autoimport-stuck-plan-closure-20261102/MERGE.md)（已获合并及制品准备授权；未上线、未执行真实闭合）。

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `jackyun-7792-receipt-recovery-20261010` | 2 | [吉客云 7792 已提交销售回执与组合装续导](../jackyun-7792-receipt-recovery-20261010/README.md) |
| `jackyun-browser-preflight-20261013` | 1 | [吉客云浏览器 PID 校验失败的安全闭合](../jackyun-browser-preflight-20261013/REPORT.md) |
| `jackyun-download-recovery-20261009` | 2 | [吉客云已绑定库存下载重试与自动续跑](../jackyun-download-recovery-20261009/REPORT.md) |
| `jackyun-full-restart-20261018` | 2 | [吉客云部分失败后的五表重新采集](../jackyun-full-restart-20261018/REPORT.md) |
| `jackyun-live-test-20261014` | 4 | [吉客云自动恢复：本次发布与真实恢复结果](../jackyun-live-test-20261014/FINAL_REPORT.md) |
| `jackyun-review-revision-20261102` | 1 | [吉客云时钟反审小范围修订](../jackyun-review-revision-20261102/REPORT.md) |
| `jackyun-unified-recovery-20261013` | 7 | [吉客云完整恢复与重试](../jackyun-unified-recovery-20261013/REPORT.md) |
| `tmall-seven-day-direct-20261007` | 2 | [天猫六店近七日查缺、P/M 直连与每日货品](../tmall-seven-day-direct-20261007/REPORT.md) |
| `tmall-seven-day-gap-loop-20261008` | 2 | [天猫近七天全部缺口逐日补齐候选](../tmall-seven-day-gap-loop-20261008/REPORT.md) |
| `workflow-market-masitu-recovery-20261007` | 1 | [京东市场与天猫马思图：修复候选及马思图恢复](../workflow-market-masitu-recovery-20261007/REPORT.md) |

## 运行维护

| 任务目录 | 文档数 | 入口 |
| --- | --- | --- |
| `startup-first-batch-20261018` | 1 | [旧进程记录防复发与钉钉重复扫描优化](../startup-first-batch-20261018/REPORT.md) |
| `ordinary-user-controls-20261014` | 1 | [当前登录账号的普通权限控制](../ordinary-user-controls-20261014/REPORT.md) |
| `runtime-risk-readonly-audit-20261009` | 3 | [剩余运行风险调查报告](../runtime-risk-readonly-audit-20261009/REPORT.md) |
| `startup-recovery-continuation-20261012` | 4 | [续接修复报告](../startup-recovery-continuation-20261012/REPORT.md) |
| `startup-recovery-integration-20261012` | 5 | [整合恢复包交付状态](../startup-recovery-integration-20261012/REPORT.md) |
| `startup-status-receipt-safety-20261012` | 11 | [Status receipt safety repair](../startup-status-receipt-safety-20261012/REPORT.md) |
| `watchdog-census-transport-20261012` | 1 | [已批准诊断更新的目录参数纠正](../watchdog-census-transport-20261012/SCOPE.md) |
| `watchdog-native-census-20261012` | 3 | [验证与审查事实](../watchdog-native-census-20261012/REPORT.md) |
| `watchdog-recovery-install-safe-20261011` | 3 | [看门狗恢复闭合、安装事务和完整诊断](../watchdog-recovery-install-safe-20261011/REPORT.md) |
| `watchdog-stability-20261011` | 2 | [运行监控稳定性排查与通知修复](../watchdog-stability-20261011/REPORT.md) |

[AI158 控制采用历史回执](../ai158-control-adoption-20261104/REPORT.md)

[AI158 发布历史回执](../ai158-publication-20261105/REPORT.md)
