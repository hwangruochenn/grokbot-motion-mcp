# 系统架构设计文档（ARCHITECTURE）— Perihelion

本系统采用 **「薄连接层（Thin Protocol Harness）+ 厚策略与评测底座（Thick Policy & Eval Plane）」** 架构，保证每一层逻辑、数学公式与 SQL 表结构完全白盒可控。

---

## 1. 跨端部署与接入拓扑

针对 Grokbot 客户端既支持**本地 `stdio` 启动命令**（进程跑在本机）、又支持**远程 HTTPS MCP 连接器**（请求来自 Grok 云端容器）的特点，后端采用**核心逻辑单实例、协议双挂载**设计：

```mermaid
sequenceDiagram
    autonumber
    participant G as Grokbot 客户端
    participant MCP as FastMCP / FastAPI (:8000)
    participant R as Hybrid + Bandit Router
    participant V as Sub-beat Verifier
    participant DB as SQLite WAL + sqlite-vec
    participant OS as Overlay Studio (人工定稿)

    G->>MCP: search_motion_cards(asr_window, discourse_hint, duration_sec)
    MCP->>R: 解析查询意图 & 估算可用时长
    R->>DB: 双路向量检索 + 素材/时长硬过滤 + 读取 Bandit(α, β)
    DB-->>R: Top-K 候选卡 + 易混辨析规则 + 历史负例
    R-->>G: 返回精简 Top-3 候选卡契约 (含 cue_chain)
    G->>MCP: verify_choreography_plan(draft_plan, asr_segments)
    MCP->>V: 执行单调性 / 槽位数 / 子节拍吸附硬校验
    V-->>G: structured_errors[] (若违规，Grokbot 局部自修重提)
    G->>OS: 输出通过校验的初稿 draft.json
    OS->>MCP: POST /api/v1/feedback/diff (draft_plan, final_exported_plan)
    MCP->>DB: 提取偏好对 (chosen vs rejected)，更新 Bandit 与错题记忆
```

- **本机直连模式**：Grokbot 直接配置启动命令 `uv --directory <path> run python -m perihelion.mcp_server`（`stdio` 传输，零网络开销）。
- **远程隧道模式**：通过 Cloudflare Tunnel 暴露本地 `:8000/mcp` HTTPS 端点，由 FastAPI 中间件执行 `Bearer Token` 鉴权、滑动窗口限流与 `event_id` 幂等保护，重型视频与私有 JSON 库无需上云。

---

## 2. 核心数据契约（Pydantic v2 Models）

严格对齐上游 Codex 提取的真实 JSON 结构（见 `data/samples/fredtalk_dsphere.json`）：

```python
from pydantic import BaseModel, Field, model_validator

class ActionBeat(BaseModel):
    source_sec: float = Field(ge=0.0)
    clip_sec: float = Field(ge=0.0, description="卡片内部相对起始秒数")
    cue: str = Field(min_length=1, description="口播触发时机概括，如'话锋转向实际工作'")
    action: str = Field(min_length=1, description="画面视觉动作描述")

class AsrSegment(BaseModel):
    start: float = Field(ge=0.0)
    end: float = Field(ge=0.0)
    text: str

class ChoreographyCard(BaseModel):
    card_uid: str                    # 全局唯一ID: "{author}:{video_hash}:{id}"
    id: str                          # 原片局部ID: 如 "hook", "pain", "A", "parts"
    title: str                       # 修辞标题: 如 "把抽象痛点摊成三个日常任务"
    intent: str                      # 叙事意图: 如 "先承认已有能力，再展示观众真正卡在哪些事上"
    tags: list[str]
    materials: list[str]             # 按分号拆解后的必需素材槽位列表
    duration: float                  # end - start
    actions: list[ActionBeat]
    asr: list[AsrSegment]
    overlay_match: dict | None = None

    @model_validator(mode="after")
    def check_monotonic_beats(self) -> "ChoreographyCard":
        secs = [b.clip_sec for b in self.actions]
        if secs != sorted(secs):
            raise ValueError("actions[].clip_sec 必须严格非递减")
        return self
```

---

## 3. 存储层设计（SQLite WAL + `sqlite-vec` 极简 4 表）

使用单文件 SQLite（开启 `PRAGMA journal_mode=WAL;` 支持并发读写）配合 `sqlite-vec` 虚拟表，无需外部重型向量库依赖：

1. **`cards`（组合动效主表）**：
   - `card_uid TEXT PRIMARY KEY`, `raw_id TEXT`, `author TEXT`, `title TEXT`, `intent TEXT`, `tags_json TEXT`, `materials_json TEXT`, `cue_chain TEXT`（拼接如 `"列举已掌握的能力 -> 话锋转向实际工作 -> 连续报出三项任务"`）, `duration REAL`, `card_json TEXT`, `content_hash TEXT UNIQUE`。
   - 配套向量虚表 `cards_vec`：存储**双路 Embedding**——`intent_vec`（编码 `title + intent + cue_chain`，表征抽象修辞结构）与 `utterance_vec`（编码原片 `asr` 拼接文本，表征口播语感）。
2. **`bandit_arms`（Contextual Bandit 策略状态表）**：
   - `(discourse_tag TEXT, card_uid TEXT) PRIMARY KEY`, `alpha REAL DEFAULT 2.0`, `beta REAL DEFAULT 1.0`, `impressions INT DEFAULT 0`, `accepts INT DEFAULT 0`, `updated_at TEXT`。
3. **`episodic_memories`（对比式错题与辨析规则表）**：
   - `mem_id TEXT PRIMARY KEY`, `mem_type TEXT`（`edit_diff` 人工换卡负例 / `disambiguation` 易混卡辨析规则）, `trigger_text TEXT`, `rejected_card_uid TEXT`, `chosen_card_uid TEXT`, `rule_note TEXT`, `active INT DEFAULT 1`（配套 `memories_vec` 检索相似语境）。
4. **`eval_runs`（离线评测与 RSI 版本门禁账本）**：
   - `run_id TEXT PRIMARY KEY`, `policy_version TEXT`, `dataset_hash TEXT`, `recall_at_3 REAL`, `hit_at_1 REAL`, `subbeat_mae REAL`, `promoted INT`, `metrics_json TEXT`, `created_at TEXT`。

---

## 4. 核心算法机制

### 4.1 两阶段混合检索 + Thompson Sampling 重排（`router.py`）
- **Stage 1 硬过滤与双路召回（Top-15）**：
  - 时长容差过滤：$0.5 \cdot d_{\text{card}} \le d_{\text{segment}} \le 2.0 \cdot d_{\text{card}}$。
  - 双路余弦得分融合（同时捕捉“修辞骨架”与“台词口吻”）：
    $$S_{\text{sem}}(q, c) = 0.65 \cdot \cos\big(E(q_{\text{intent}}), c_{\text{intent\_vec}}\big) + 0.35 \cdot \cos\big(E(q_{\text{asr}}), c_{\text{utterance\_vec}}\big)$$
- **Stage 2 在线 Bandit 探索-利用重排（Top-3）**：
  - 对召回候选卡在当前修辞标签 $k$ 下从 Beta 后验分布采样：$\theta_{k,c} \sim \text{Beta}(\alpha_{k,c}, \beta_{k,c})$。
  - 综合排序分（兼顾语义相关性与创作者审美探索）：
    $$S_{\text{final}}(q, c) = 0.75 \cdot S_{\text{sem}}(q, c) + 0.25 \cdot \theta_{k,c} - P_{\text{recent}}(c)$$
    其中 $P_{\text{recent}}(c)$ 为同视频相邻段落重复使用同一模板的多样性惩罚项。
  - **动态辨析注入**：若 Top-3 中同时命中高混淆卡片对（如 `A` 排他选一 vs `parts` 整体包含），自动附加 `episodic_memories` 中的一句话对比规则与最近 1 条人工纠错案例。

### 4.2 确定性子节拍校验器（`verifier.py`）
对 Grokbot 提交的编排草案执行 4 项零幻觉硬检查，任一失败返回结构化修复指令：
1. **区间合法性**：卡片 `[start, end]` 不越界且同轨不重叠。
2. **子节拍单调性**：映射后的内部动作触发时间 $t_1 < t_2 < \dots < t_m$ 严格递增，且首尾落在卡片区间内。
3. **ASR 转折锚点吸附**：每个关键 `action.cue` 绑定的绝对秒数，距离最近一句 ASR 分句起点的偏差 $\Delta t \le 0.8\text{s}$，防止动作切在半句话中间。
4. **素材槽位完备性**：提供的素材参数数量满足 `materials` 槽位要求。

### 4.3 隐式 Diff 学习与离线 RSI 门禁（`feedback.py` & `eval_runner.py`）
- **在线轻量更新（Implicit Diff → Bandit & Episodic Memory）**：
  - 对比 `draft_plan` 与导出成片 `final_plan`（通过 `event_id` 幂等去重）：
    - **保留采纳（Kept）**：$\alpha \leftarrow \alpha + 1.0$；
    - **微调子节拍但保留卡片（Tweaked）**：$\alpha \leftarrow \alpha + 0.5$；
    - **手动换卡（Replaced $c_{\text{old}} \to c_{\text{new}}$）**：$c_{\text{old}}$ 的 $\beta \leftarrow \beta + 1.5$，$c_{\text{new}}$ 的 $\alpha \leftarrow \alpha + 1.5$，并写入一条 `edit_diff` 对比记忆（记录原台词、错选卡与正选卡）。
  - **防短期风格污染**：支持标记 `session_only=True` 的特例视频，不写入全局长期 Bandit 权重。
- **离线自进化门禁（Offline RSI Loop）**：
  1. **Evaluator**：使用 `asyncio.Semaphore(8)` 并发回放验证集（输入原片 `asr`，遮蔽原片选卡，评测 `Recall@3`、`Hit@1`、`Sub-beat MAE`）。
  2. **Proposer**：自动统计混淆矩阵（Confusion Matrix）中最高频误选的卡片对 $(c_i, c_j)$，对比二者 `intent` 与 `cue_chain` 生成候选辨析规则。
  3. **Gatekeeper（防退化门禁）**：仅当新策略在保留测试集上 **`Hit@1` 净提升且无单视频严重退化**时，才将规则 `active` 置为 `1` 并递增策略版本号，否则自动回滚。

---

## 5. 对外接口契约（MCP Tools & REST Endpoints）

| 协议 | 名称 / 路径 | 核心输入 | 核心输出 |
| :--- | :--- | :--- | :--- |
| **MCP Tool** | `search_motion_cards` | `asr_segments`, `discourse_hint`, `used_card_ids` | Top-3 候选卡详情、动作链 `cue_chain`、易混辨析提示 |
| **MCP Tool** | `verify_choreography_plan` | `draft_cards[]`, `asr_segments[]` | `passed: bool`, `violations[]`, `suggested_fixes[]` |
| **MCP Tool** | `record_export_feedback` | `event_id`, `draft_plan`, `final_plan`, `session_only` | 更新后的 Bandit 摘要与新增错题记忆 ID |
| **REST API** | `POST /api/v1/cards/ingest` | 提取 JSON 路径或 Payload | 新增/跳过卡片计数与索引耗时 |
| **REST API** | `POST /api/v1/cards/search` | 同 `search_motion_cards` | Top-3 候选列表及各项子分数拆解（便于调试与前端展示） |
| **REST API** | `POST /api/v1/feedback/diff` | 同 `record_export_feedback` | 幂等处理状态与策略参数变更记录 |
| **REST API** | `GET /api/v1/eval/leaderboard` | `limit` | 历次消融实验与 RSI 版本指标对比表 |
