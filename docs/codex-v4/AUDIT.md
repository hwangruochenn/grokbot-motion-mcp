# 工作区审计 · 2026-12-15

HEAD e50de243。审计对象为当前工作树，含大量未跟踪源码、文档、样例及已有 .gitignore 修改。仅克隆 HEAD 或按 HEAD 创建独立工作树会漏掉现有实现。分发前核对下列文件存在，禁止清理、回滚或整目录提交。以下路径相对 src/perihelion/。审计限于接口和重点路径，未做全量质量认证。

| 模块 | 保留和复用 | 改造点与风险 |
|---|---|---|
| M1、M2 | projects/workflow.py、context_builder.py、intent_analysis.py、intent.py、alignment.py | 接 Codex 结构化输出，沿用已有类型。检验原文引用、切分覆盖和时间锚点。保留旧模型对照 |
| M3、M4 | card_retrieval/rebuild.py、index.py、search.py，m4/pool.py、rank.py | 本次 data 根目录未见 card_retrieval.db。先读有效配置和实际覆盖率，确认索引来源。历史缺失动作序列要显式计数，无动作不可伪造局部证据 |
| MCP | mcp_server.py 已有 search_motion_cards、get_motion_card、verify_choreography_plan、record_export_feedback 和审核会话工具 | 先查旧检索实际路由，再注册新版组合检索、原片证据和项目工具，保持老客户端行为 |
| M5 | motion/inputs.py、schemas.py、planner.py、review.py | 全片方案与逐镜计划分层，复用已有 motion 协议。对照 docs/M6_TO_M5.md 和 M6_FROM_M5.md 核实差异 |
| M6 | render/source.py、styles.py，runtime/codex_motion.py 的受限单镜头入口 | 分组工作区、产物清单、实际预览证据与跨镜检查。保留旧模式用于回归 |
| M7 | runtime/graph.py、scheduler.py、store.py、policy.py、bridge.py、ports.py、codex_activity.py | sdk_worker.py 为可选只读调用，禁用 MCP 和 shell，返回最终文本。保留隔离，另接持续会话、事件、取消和恢复，不把它直接放宽成全权限执行器 |
| M8 | runtime/creator.py、review8.py 及同名 HTML，assembly.py、assembly_agent.py | 复用 Command.version、revision_id、manifest_revision、锁定、撤销和 outbox。旧任务接管后防止两套写入口并存 |
| M9 | observability/evidence.py、evaluation.py、tracing.py、api.py | 已有本地采集和可选 Langfuse 发送入口。扩展版本证据及脱敏字段，验证缺口、去重和重放。未验证远端接收 |
| M10 | feedback.py、router.py 及历史反馈 | 保留历史评分，新增有范围、来源、生命周期的偏好。一次选卡反馈不能直接变成长期审美规则 |

## 开发前检查

先读 docs/M7_RUNTIME_CONTRACT.md、M7_IMPLEMENTATION.md、M8_IMPLEMENTATION.md、M9_HANDOFF.md、M9_IMPLEMENTATION.md。以代码实际写入路径验证文档，发现冲突先补适配测试。生产数据库和现有项目只读检查，不重建索引，不迁移原件。测试范围见 ACCEPTANCE.md。
