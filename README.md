# Perihelion (`perihelion`)

> **面向口播视频创作的组合动效检索路由、子节拍确定性校验与自进化评测引擎**  
> `Python 3.12` · `FastAPI` · `FastMCP` · `Pydantic v2` · `SQLite + sqlite-vec` · `Asyncio`

`perihelion`（近日点）是与 [Aphelion (Overlay Studio)](https://github.com/RchenHuang/aphelion)（远日点）配对构建、独立解耦的 **Python 策略决策、外接记忆与离线自进化（RSI）后端**。

在前沿基座模型与通用客户端 Agent（如 Grokbot / Claude / Codex）规划能力极强的今天，早期复杂的硬编码多 Agent 状态机正在贬值；真正的工程瓶颈转移到了 **领域上下文供给（Context Routing）、细粒度时间轴确定性校验（Verifier）与人类偏好闭环自进化（Eval & RSI）**。本项目专注于用约 1,200 行全白盒、高可测的现代 Python 工程代码解决这一核心闭环。

---

## 文档导航

| 文档 | 说明 |
| :--- | :--- |
| **[产品需求文档 (docs/PRD.md)](./docs/PRD.md)** | 业务背景、四大核心痛点、端到端用户旅程、功能范围（P0 / P1 / Non-Goals）与量化验收指标 |
| **[系统架构设计 (docs/ARCHITECTURE.md)](./docs/ARCHITECTURE.md)** | 跨端部署拓扑（MCP `stdio` + HTTPS）、Pydantic 数据契约、SQLite 4 表与双路向量设计、Hybrid + Bandit 路由公式、子节拍校验器与离线 RSI 机制 |
| **[14 天实施与学习路线图 (docs/ROADMAP.md)](./docs/ROADMAP.md)** | 按天拆解的开发里程碑、配套 Python 后端核心考点清单与面试白盒复盘指南 |
| **[真实提取样本 (data/samples/fredtalk_dsphere.json)](./data/samples/fredtalk_dsphere.json)** | 从头部科技博主成片提取的 14 张多阶段组合动效结构化基准样本 |

---

## 1. 核心问题：为什么不能把动效库直接塞进 Prompt？

单卡贴纸阶段（如“台词出现百分比就放圆环图”）只需简单关键词触发；但真正决定科技口播质感的 **组合动效（Composite Choreography）** 内部包含多个随口播转折推进的子动作时间线（Sub-beats）。随着后台提取流水线（Codex）持续运转、组合动效突破百张规模，传统全量 Prompt 直出方案会出现四大失效：

| 痛点维度 | 静态全量 `SKILL.md` 直塞方案 | `perihelion` 工程解法 |
| :--- | :--- | :--- |
| **上下文淹没与高频偏置** | 上百张卡片 Schema 全量塞入上下文，触发 *Lost-in-the-Middle*，模型反复只挑最眼熟的 3–5 张卡，新提取好卡零曝光 | **两阶段混合路由（Hybrid Retrieval）**：双路语义向量（修辞意图 + 口播语感）结合时长/素材槽位硬过滤，每段精准召回 Top-3 候选 |
| **表面相似、修辞相反的误选** | 同样在“报四五个名词”，模型分不清该用 **`A` 卡（多候选横向并列后淘汰选一）** 还是 **`parts` 卡（五部件依次装入同一容器）** | **修辞拓扑匹配 + 对比式辨析记忆**：提取 `actions[].cue` 动作链签名，并针对易混卡片对（Confusable Pairs）动态注入一行辨析规则 |
| **内部子动作与口播脱节** | 组合卡内部的 `+0.0s 承认现状 → +3.5s 缩小让位 → +4.3s 连弹三项痛点` 靠模型盲猜秒数，导致转折错位 | **确定性子节拍校验器（Sub-beat Verifier）**：硬性检查子节拍单调性、ASR 语句边界吸附误差与素材槽位完整性，驱动 Agent 局部自修正 |
| **人类审美修改无法沉淀** | 创作者在 Overlay Studio 里把模型初选的 X 卡手动换成了 Y 卡并导出成片，下一期模型依然犯同样错误 | **隐式 Diff 驱动 Bandit + 离线 RSI**：对比 `初选草案 vs 导成片定稿` 自动提取偏好对，在线更新 Thompson Sampling 参数，离线门禁验证晋升 |

---

## 2. 生态架构总览

```mermaid
flowchart LR
    subgraph Extractor["上游资产层 (Mac / Windows)"]
        Codex["Codex 动效提取流水线\n视频抽帧 + Whisper ASR"] --> JSONLib[("组合动效 JSON 库\n(title / intent / actions / asr)")]
    end

    subgraph Engine["Aphelion Policy Engine (Python FastAPI + FastMCP)"]
        Ingest["1. Ingest & Indexer\nPydantic 校验 + 双路 Embedding"]
        Router["2. Hybrid + Bandit Router\n语义召回 + Thompson Sampling 重排"]
        Verifier["3. Sub-beat Verifier\n子节拍时间戳对齐与槽位硬校验"]
        Learner["4. Diff Learner & RSI Eval\n隐式偏好采集 + 离线消融门禁"]
        DB[("SQLite WAL + sqlite-vec\ncards / bandit_arms / episodes / eval_runs")]

        Ingest --> DB
        DB <--> Router
        DB <--> Learner
    end

    subgraph Client["Agent 编排层"]
        Grokbot["Grokbot 客户端\n(本地 stdio 或远程 HTTPS MCP)"]
    end

    subgraph Studio["渲染与交互层"]
        Overlay["Overlay Studio 工作台\n时间轴微调 + 导出透明 MOV"]
    end

    JSONLib --> Ingest
    Grokbot <-->|"search_motion_cards\nverify_choreography_plan"| Router
    Grokbot <--> Verifier
    Grokbot -->|"输出初选编排 draft.json"| Overlay
    Overlay -->|"导出定稿 final.json\n回传修改 Diff"| Learner
```

---

## 3. 代码目录结构（目标形态）

项目遵循简洁清晰的现代 Python `src` 布局，拒绝过度抽象与黑盒封装：

```text
perihelion/
├── pyproject.toml                 # uv 项目依赖与工具配置 (ruff, pytest, mypy)
├── README.md                      # 项目总览与快速入口
├── docs/
│   ├── PRD.md                     # 产品需求、业务闭环与验收标准
│   ├── ARCHITECTURE.md            # 核心算法公式、表结构与 API/MCP 接口设计
│   └── ROADMAP.md                 # 14 天开发计划与 Python 后端核心知识点映射
├── data/
│   └── samples/
│       └── fredtalk_dsphere.json  # 真实博主视频提取的 14 张组合动效基准样本
├── src/
│   └── perihelion/
│       ├── config.py              # Pydantic Settings 环境变量与路径管理
│       ├── schemas.py             # 核心数据契约 (Card, ActionBeat, Plan, DiffFeedback)
│       ├── store.py               # SQLite 异步/事务存储与 sqlite-vec 双路向量检索
│       ├── ingest.py              # 提取 JSON 清洗、动作链签名构建与幂等增量入库
│       ├── router.py              # 两阶段混合检索 + Thompson Sampling Bandit 重排
│       ├── verifier.py            # 子节拍时间单调性、ASR 转折点吸附与素材槽位校验器
│       ├── feedback.py            # 初稿 vs 定稿 Diff 解析、Bandit 更新与错题记忆写入
│       ├── eval_runner.py         # 基于 asyncio.Semaphore 的并发离线评测与 RSI 门禁
│       ├── api.py                 # FastAPI REST 服务 (含 Bearer 鉴权、限流与健康检查)
│       └── mcp_server.py          # FastMCP 工具封装 (同时支持本地 stdio 与 HTTP SSE)
└── tests/
    ├── test_schemas_ingest.py     # 数据校验与幂等入库单测
    ├── test_router_bandit.py      # 混合检索与 Beta 分布更新单测
    ├── test_verifier.py           # 子节拍越界与槽位缺失拦截单测
    └── test_feedback_eval.py      # Diff 偏好提取与离线评测回归测试
```

---

## 4. 快速开始（开发命令预览）

```powershell
# 1. 初始化虚拟环境并安装依赖 (使用 uv)
uv sync

# 2. 导入上游提取的组合动效 JSON 样本库
uv run python -m perihelion.ingest --input data/samples/

# 3. 启动本地 FastAPI 服务 (:8000)
uv run uvicorn perihelion.api:app --reload --port 8000

# 4. 启动本地 stdio MCP Server (供本机 Grokbot 客户端直接挂载)
uv run python -m perihelion.mcp_server

# 5. 运行离线基准消融评测 (Baseline vs Hybrid vs Hybrid+Bandit+Memory)
uv run python -m perihelion.eval_runner --dataset data/samples/

# 6. 运行全部单元测试与类型检查
uv run pytest -q
```
