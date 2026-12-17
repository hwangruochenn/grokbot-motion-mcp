# 开发会话 A · 运行管理与集成

请在 E:\aphelion\perihelion 直接完成本线代码和测试。先读 docs/codex-v4 下的 [架构](README.md)、[审计](AUDIT.md)、[契约](CONTRACT.md)、[验收表](ACCEPTANCE.md) 及本线现有交接文档。检查 git status，未跟踪文件也属于工作成果。缺少现有模块时先报告工作树差异。

## 负责范围

源码路径相对 src/perihelion/。runtime/ 下新增 session、contracts 和调度适配模块，负责 scheduler.py、store.py、studio.py 的集成入口。 本线另建 tests/test_v4_a.py。涉及共享入口的变更交给所有者，不覆盖其他会话修改。

## 实施

先交付共享模型、合法和非法样例、模拟会话及事件订阅接口。接入 App Server 主会话与分组会话，保留 CLI 显式兼容模式。实现审批、调度、恢复、迟到结果隔离和并发配置。负责最终组装，其他组提供注册函数。

先向 B/C/D/E 交付样例和接口，再继续调度开发。 Skill 只保留必要步骤和交付约束，详细结构引用协议。沿用现有机制，避免重复造轮子。

## 验收与交付

模拟断连、重复审批、过期结果、锁定冲突、额度耗尽和重启续跑。断言不重复派发、不越权写入。 回归重点包括 test_runtime.py、test_runtime_flow.py、test_codex_motion.py。测试使用临时项目、离线替身和本地素材，禁止改原库、泄露凭证、触发付费调用或发布。交付变更文件、调用示例、实际测试结果、未验证项和给其他组的接线说明。
