# 开发会话 C · 动效制作与合成

请在 E:\aphelion\perihelion 直接完成本线代码和测试。先读 docs/codex-v4 下的 [架构](README.md)、[审计](AUDIT.md)、[契约](CONTRACT.md)、[验收表](ACCEPTANCE.md) 及本线现有交接文档。检查 git status，未跟踪文件也属于工作成果。缺少现有模块时先报告工作树差异。

## 负责范围

源码路径相对 src/perihelion/。render/、runtime/codex_motion.py、assembly.py、assembly_agent.py 和 producer、composer 两个 Skill。 本线另建 tests/test_v4_c.py。涉及共享入口的变更交给所有者，不覆盖其他会话修改。

## 实施

按分组复用源码，映射已有 M5/M6 协议。在分配目录生成预览、取帧和自检，提交导演审核。单个合成 Agent 根据有序清单处理视频、字幕、音轨，保留可重现命令和产物摘要。缺素材返回结构化阻塞。

依赖尚未就绪时按契约注入模拟服务，联调时切换真实实现，不得把模拟结果标记为真实完成。 Skill 只保留必要步骤和交付约束，详细结构引用协议。沿用现有机制，避免重复造轮子。

## 验收与交付

用五卡案例验证两次聚焦、实际帧变化、无黑帧异常、时长和音画同步。模拟越权路径、失效输入、局部重做，检查锁定产物哈希。 回归重点包括 test_render_style.py、test_codex_motion.py，新增独立合成测试。测试使用临时项目、离线替身和本地素材，禁止改原库、泄露凭证、触发付费调用或发布。交付变更文件、调用示例、实际测试结果、未验证项和给其他组的接线说明。
