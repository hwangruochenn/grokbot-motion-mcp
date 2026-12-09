# 14 天实施与 Python 后端突击路线图（ROADMAP）

> **核心原则：「做减法、全白盒、真跑通」**  
> 每一天写出的代码控制在 **100–150 行精悍 Python** 以内，写完一个模块就同步吃透对应的 Python 后端高频面试考点，确保简历上写的每一张表、每一条公式、每一个异步接口都能在面试官深挖时对答如流。

---

## 1. 按天实施里程碑与知识点映射

| 阶段 | 天数 | 工程交付产物 | 同步吃透的 Python 后端 / Agent 考点 | 当日验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 1<br>数据契约与存储底座** | **Day 1** | `pyproject.toml`、`config.py`、`schemas.py` | `uv` 现代包管理、Python 类型注解（`typing`）、**`Pydantic v2`**（`Field` 约束、`@model_validator` 单调性校验、序列化机制） | 用 `pytest` 跑通 `fredtalk_dsphere.json` 14 张组合卡解析，故意构造乱序 `clip_sec` 能精准报错拦截 |
| | **Day 2** | `store.py`、`ingest.py` | 上下文管理器（`with` / `@contextmanager`）、**SQLite WAL 并发事务**、`content_hash` 幂等去重、`sqlite-vec` 向量存取 | 连续两次运行 `ingest` 导入样本库，第二次幂等跳过零重复；4 张核心表结构创建完毕 |
| **Phase 2<br>混合路由与硬校验器** | **Day 3** | `router.py`（Stage 1 双路向量混合召回） | 余弦相似度向量化计算、时长容差硬过滤、为什么需要 **「修辞意图向量 + 口播语感向量」双路融合** | 输入一段“列举多项痛点转折”口播，Top-3 稳定召回 `pain` 卡而非普通单卡 |
| | **Day 4** | `router.py`（Stage 2 Bandit 重排 + 易混辨析注入） | **Contextual Bandit vs 全量 RL 微调的取舍**、Beta 分布共轭先验更新与 **Thompson Sampling** 探索-利用平衡 | 单测验证模拟正负反馈后 `alpha / beta` 分布变化符合预期；同视频连续选卡具备多样性惩罚 |
| | **Day 5** | `verifier.py`（确定性子节拍校验器） | Agent 工程中的 **Deterministic Verifier（零幻觉护栏）** 设计、区间重叠检测、二分查找最近 ASR 句子边界 | 构造越界、逆序、切在半句话中间的脏编排 JSON，校验器 100% 拦截并输出结构化修复提示 |
| **Phase 3<br>双协议接入与联调** | **Day 6** | `api.py`（FastAPI 服务） | **`FastAPI` 核心机制**：`lifespan` 生命周期、`Depends` 依赖注入、Bearer 鉴权中间件、HTTP 状态码与幂等键设计 | `uvicorn` 启动服务，Swagger `/docs` 下所有接口可调通，未带 Token 请求返回 `401` |
| | **Day 7** | `mcp_server.py` + Grokbot 客户端联调 | **MCP 协议原理**（`stdio` 标准流通信 vs HTTP SSE 远程连接器）、工具描述（Tool Docstring）上下文优化 | Grokbot 客户端成功识别并调用 `search_motion_cards` 与 `verify_choreography_plan` 跑通一期真实字幕 |
| **Phase 4<br>自进化闭环与并发评测** | **Day 8** | `feedback.py`（隐式 Diff 解析与错题记忆） | **Implicit Feedback 偏好挖掘**（Kept / Tweaked / Replaced 三级信号）、`session_only` 防短期风格污染机制 | 提交一组 `draft.json` 与手动换卡后的 `final.json`，自动生成对比错题记录并更新 Bandit 权重 |
| | **Day 9** | `eval_runner.py`（异步并发基准评测） | **`asyncio` 异步编程重中之重**：Event Loop 原理、`asyncio.gather`、`asyncio.Semaphore` 并发限流、`httpx.AsyncClient` 连接池复用 | 对多期提取视频数据集并发跑完三组消融实验（`Baseline` / `+Hybrid` / `+Bandit+Memory`），生成真实指标表 |
| | **Day 10** | 离线 RSI 辨析提炼与防退化门禁 | **Proposer-Verifier-Gatekeeper 离线自进化范式**、混淆矩阵分析、防 Reward Hacking 与防集外退化回滚 | 自动从易混对（如 `A` vs `parts`）生成辨析规则，验证测试集 `Hit@1` 净增后晋升策略版本 |
| **Phase 5<br>工程收口与面试突击** | **Day 11** | 完善 `tests/`、`Dockerfile`、补充真实样本跑分 | `pytest` 夹具（`fixture` / `tmp_path` 隔离测试库）、Docker 多阶段精简构建 | 单测覆盖率 ≥ 85%，拿到真实的 `Recall@3`、`Hit@1`、`Sub-beat MAE` 实验提升曲线 |
| | **Day 12** | 更新主仓与本仓 `README.md` 门面、定稿简历 | **GitHub 30 秒归属权叙事**：清晰划清「上游渲染画布」与「本人独立构建的策略路由与评测中台」边界 | 简历两段核心项目经历（Python 策略与 RSI 引擎 + 多端控制与评测架构）精炼定稿 |
| | **Day 13–14** | 高压白盒模拟面试拷打（2 轮） | Python 高频八股（**GIL 与协程/多线程区别、装饰器、生成器 `yield`、内存管理与引用计数**）+ 项目深挖追问 | 不看代码能手画系统数据流图、流利回答全部 20 道灵魂追问，Day 15 正式批量投递寒假/日常实习 |

---

## 2. 面试高频「灵魂追问」白盒自检清单（提前带着问题写代码）

在接下来两周写每一行代码时，随时对照以下 6 个面试官必问问题：

1. **架构演进问**：*“你早期写过多 Agent Loop，后来为什么抛弃了，转而做这个 Policy & Verifier 后端？”*
   - **答法锚点**：基模原生推理变强后，重度硬编码状态机反而限制泛化（Bitter Lesson）；真正的瓶颈在于百张级组合卡导致的上下文注意力稀释、修辞同构混淆与秒级子节拍对齐，因此转为 **Thin Agent Harness + Thick Context/Verifier/Eval Plane**。
2. **算法选型问**：*“你说做了自进化和偏好优化，为什么用 Contextual Bandit + 检索错题记忆，而不是直接跑 DPO / GRPO 微调？”*
   - **答法锚点**：① 样本规模与冷启动：个人/垂类创作者初期真实精修反馈在百条量级，微调权重极易过拟合且无法实时生效；② 动态动作空间：Codex 每天都在往库里新增动效卡，词表外新卡无需重训模型即可通过语义先验 + Thompson Sampling 探索激活；③ 完全白盒可回滚。
3. **检索细节问**：*“同样都在报四五个名词，你的路由怎么区分『多选一淘汰（`A` 卡）』和『五部件拼成整体（`parts` 卡）』？”*
   - **答法锚点**：双路向量将 `intent + actions[].cue` 动作链单独编码，并在 Top-K 命中高频混淆对时，动态挂载离线 RSI 提炼的对比辨析规则（Disambiguation Note）。
4. **记忆防污染问**：*“如果某期视频创作者只是临时换一种风格手动改了卡，你的 Bandit 和错题本岂不是被污染了？”*
   - **答法锚点**：设计了三层防护——① `session_only` 临时标记隔离单期特例；② Beta 分布温和步长更新而非一票否决硬覆盖；③ 离线 Gatekeeper 门禁要求保留评测集整体不退化才固化全局规则。
5. **Python 并发问**：*“你的离线评测跑上百个片段调用模型 API 时，怎么控制并发、防止触发 429 限流或把事件循环卡死？”*
   - **答法锚点**：使用 `httpx.AsyncClient` 复用连接池，`asyncio.Semaphore(N)` 限制最大在途协程数配合指数退避重试；本地 CPU/IO 密集的向量计算或 SQLite 批量写入注意避免阻塞主 Event Loop。
6. **指标闭环问**：*“你怎么证明你这套 RSI 是真有效，而不是自嗨？”*
   - **答法锚点**：用真实头部博主提取视频做遮蔽回放（输入原片 Whisper ASR，预测原片真实选卡与子节拍秒数），对比 `全量直塞`、`+双路混合检索`、`+Bandit与辨析记忆` 三组消融指标（`Recall@3`、`Hit@1`、`Sub-beat MAE`）。
