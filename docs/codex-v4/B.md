# 开发会话 B · 导演、检索与 MCP

请在 E:\aphelion\perihelion 直接完成本线代码和测试。先读 docs/codex-v4 下的 [架构](README.md)、[审计](AUDIT.md)、[契约](CONTRACT.md)、[验收表](ACCEPTANCE.md) 及本线现有交接文档。检查 git status，未跟踪文件也属于工作成果。缺少现有模块时先报告工作树差异。

## 负责范围

源码路径相对 src/perihelion/。projects/、card_retrieval/、m4/、motion/、mcp_server.py 和 director Skill。 本线另建 tests/test_v4_b.py。涉及共享入口的变更交给所有者，不覆盖其他会话修改。

## 实施

用既有 IntentFrame 统一 Codex 与 Qwen 输出。串联多路检索与重排，向导演提供排名、原片关键帧及局部动作。记录强制检索证据、局部复用、组合或弃用原因。生成全片方案及逐镜计划，校验引用。为 A/C/E 的服务统一注册工具，禁止业务逻辑复制。

依赖尚未就绪时按契约注入模拟服务，联调时切换真实实现，不得把模拟结果标记为真实完成。 Skill 只保留必要步骤和交付约束，详细结构引用协议。沿用现有机制，避免重复造轮子。

## 验收与交付

覆盖空候选、索引缺失、动作越界、原文错引、多卡组合及旧 MCP 客户端。不得运行全库重建。 回归重点包括 test_project_m2.py、test_card_retrieval_search.py、test_m4.py、test_motion_planner.py、test_api_mcp.py。测试使用临时项目、离线替身和本地素材，禁止改原库、泄露凭证、触发付费调用或发布。交付变更文件、调用示例、实际测试结果、未验证项和给其他组的接线说明。
