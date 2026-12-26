# Perihelion · Studio V4.3

Perihelion 是一个可控的多模态动效 Coding Agent。它把口播、素材和个人偏好转成分镜与 GSAP 动效代码，由 Agent Harness 管理审批、执行和恢复，再用三层评测检查工程可靠性与创作质量。

Python 3.12 · FastAPI · SQLite + sqlite-vec · Codex JSON-RPC 只读沙箱 · MCP · GSAP · FFmpeg

[基准报告](docs/studio-v4.1/BENCHMARK_REPORT.md) · [真实调用记录](docs/studio-v4.1/live_codex_results.json) · [运行时契约](docs/codex-v4/CONTRACT.md) · [评测设计](docs/studio-v4.1/AGENT_EVAL_ARCHITECTURE.md)

## 从口播到成片

长任务中断时，宿主需要知道请求是否已经发出。跨题材检索时，口播里的名词容易盖过动作结构。跨任务复用偏好时，适合阅读证据的放大动作可能破坏背景镜头。生成代码即使顺利渲染，也可能画反数据比例或挡住关键证据。下图标出了这四类问题各自的处理位置。

```mermaid
flowchart LR
    U[口播与素材] --> H[宿主状态机]
    H --> R[原库与个人选段检索]
    R --> D[导演规划]
    M[已确认偏好] --> C[条件路由与上下文组装]
    C --> D
    D --> A{人工审批}
    A --> P[只读模型生成代码]
    P --> S[静态检查]
    S -->|可修复| B[受限补丁]
    B --> S
    S -->|通过| V[浏览器渲染与 FFmpeg 合成]
    V -->|回执| H
    H --> O[只读快照与观测]
    O --> E[隔离实验与盲评]
    E -->|待人工复核| F[偏好建议]
```

### 1. Agent Harness 与长程容错

[Workflow](src/perihelion/runtime/workflow_v4.py) 持有唯一业务写权限。宿主校验版本，按规划与制作阶段设置两级人工审批。工作线程使用 [45 秒租约与 Epoch 栅栏](src/perihelion/runtime/work_queue.py)，旧线程失去租约后不能覆盖新结果。

准备、发送、等待和渲染阶段分别留下检查点。发送结果不明时先对账，避免自动重发带来重复计费。已有可信源码且满足恢复条件时，可用 **0 次模型调用**重跑本地渲染。

### 2. 多模态增强检索

原库按意图、视觉结构和运动顺序改写查询，降低题材词干扰。[候选池](src/perihelion/m4/pool.py) 默认保留 7 张整卡与 3 个局部节拍，局部命中独立计票。精排核对可复用的动作拓扑。个人选段库通过 [RRF](src/perihelion/runtime/clip_search.py) 融合本地双字词与三路向量排名，先过滤日期、版本号引起的图表误推。

精排不可用时保留融合排序，向量不可用时退回本地匹配。三个层级都保留来源和时间区间，排序质量可能变化。宿主用 FFmpeg 抽取四帧组成联系表，供导演核对动作，并用 `design_uses` 白名单约束可引用的候选。

### 3. 账本、记忆与上下文

在 **创作记忆 → 创作档案** 中，可以把反复使用的习惯放进核心规则，把只适用于特定素材的做法归档。比如，“字幕不出现制作说明”可以作为核心规则，“读财报时放大实付金额”则适合归档。两类偏好都受用户、项目和当前指令限制。

默认使用 `direct` 模式。规划时逐段、制作时逐镜头提供适用的核心规则，归档经验按 BM25、画面主题和动作目标检索，默认最多选 8 条。没有匹配信号时跳过归档。也可以在 `.env` 设置 `PERIHELION_MEMORY_MODE` 并重启工作台，切换到混合检索（`hybrid`）、按目录调用 `read_memory`（`index`）或用于对照的语义路由（`semantic`）。

每位用户的核心规则默认共用 3000 字符。确认或恢复偏好时，系统默认每累计 8 次触发一次后台整理，调用 Codex 提出精简、合并或调整层级的建议，确认后才生效。设置 `PERIHELION_MEMORY_CONSOLIDATE_EVERY=0` 可关闭自动整理。详见[创作档案与按需读取](docs/MEMORY_ON_DEMAND.md)和[路由实现](src/perihelion/runtime/memory_routing.py)。

业务事件与观测事件分流，避免遥测写入推动业务版本触发 409。个人库按所有者隔离，选段以 `clip_uid@version` 绑定版本。L1 留存行为，L2 整理可复核经验，L3 保存本人确认的原则。[规则路由](src/perihelion/runtime/memory.py) 保留为对照和降级策略。

[上下文组装](src/perihelion/runtime/context_budget.py) 将角色契约、项目规则目录和本组动态输入分成三层。按阶段比较前缀摘要，可以检查跨组复用条件。实际缓存命中与计费仍由供应商决定。

### 4. 静态诊断与受限修复

[诊断器](src/perihelion/runtime/repair.py) 使用 Node 语法检查、Acorn AST 和标准 Node 词法兜底，检查时不执行生成脚本。六类动作路由区分可恢复故障、待人工处理和必须停止的情况。只有确认的 `js_syntax`、`missing_dom_target`、`invalid_timeline_value` 才进入自动源码修复。模型只能提交唯一匹配的局部替换，宿主检查位置、字符或字面量范围，再静态复验。超出预算即停止。

### 5. 三层评测与可观测性

- **L1 固定回归**覆盖回执回放、故障夹具和验证器校准。FFmpeg 与 2D FFT 用于多尺度素材定位。[场景校验器](src/perihelion/evaluation/scene_graders.py) 接收独立事实与几何采样，检查线性映射、连续可读时长、透明度和遮挡。缺少证据时弃判。
- **L2 业务实验**从只读快照进入独立实验库。[Manifest Guard](src/perihelion/evaluation/harness.py) 阻止同时改变模型、素材、时长或无关规则。检索用池化判断，开放质量交给随机左右盲评。
- **L3 生产观察**将反馈整理为待审案例。Langfuse 导出只允许白名单字段。评测结果不会直接改写生产偏好。

真实任务的记忆路由从调用前开始自动保存镜头或段落上下文、素材标识和哈希、匹配规则版本、作用域筛选结果、旧规则预测、语义决策及预算后的实际选择，同时记录调用状态、模型名称、耗时和可得的 Token 用量。进入工作台 **运行与评测 → 三项评测 → 记忆 · 路由对照**，按制作当时的镜头上下文标注“应使用”“应跳过”或“无法判断”。明确标注且两组有结果的案例用于计算准确率、精确率、召回率、F1 和错误注入率。相同镜头输入与候选规则去重，调用次数按实际批次累计。展开“个人库累计评测”可查看跨项目指标。保存评测快照可导出 JSON，包括完整路由记录和人工标注历史。旧项目的制作记录仍可用于已有评测，缺失的历史路由输入无从自动补齐。

## 关键工程迭代记录（问题 → 实验 → 改进）

|问题|实验与观察|改进|
|---|---|---|
|遥测写入触发业务更新 409|同一业务版本下插入观测事件，再提交原命令，检查乐观锁|业务与观测分流记账，遥测不再推进业务版本，过期写入仍被拒绝|
|通用精排降低首选命中率|15 条历史查询中 14 条首选可判，Top-1 从 78.6% 降至 64.3%。3 个完整标注池中，双路 RRF 将 Pool-NDCG@3 从 0.745 提至 0.922|整卡与节拍采用 7+3 双池，个人选段采用四路 RRF。三级降级保留已有候选，原卡精排失败回退融合序，选段向量失败回退本地匹配，选段精排失败回退融合序|
|全局偏好干扰无关镜头|12 个合成案例中，无差别注入的路由正确率为 33.3%，`material_focus` 达到 100%|先检查适用条件，再保留显式绑定。该实验使用旧版软偏好预算（最多 3 条、720 字节），当前默认模式按核心与归档分层读取|
|局部故障需要整组重生成|真实模型处理 15 道合成修复题，14/15 一次通过静态复验，较整组提示节省 59.0% 输入文本字节|解析 AST 时不执行待检代码，仅允许受限补丁，提交前重新静态检查|

## 基准摘要

|证据来源|样本与边界|结果|
|---|---|---|
|historical_reviewed|15 条历史查询，部分候选缺标|cosine Hit@3 为 12/14，Qwen3 为 11/12。仅 3 个池可计算 NDCG|
|recorded_replay|匿名制作回执|11/11 终态一致|
|synthetic_fixture|24 个几何与时序夹具|TP 10、FP 0、FN 0、TN 10，3 例弃判，1 例不适用|
|synthetic_fixture|10 条双池查询|10+0 到 7+3，Full-Hit@3 从 4/10 降至 3/10，Any-Hit@3 从 4/10 升至 5/10|
|synthetic_fixture|10 条选段查询，固定单位向量|四路 RRF Hit@1 为 9/10，MRR@3 为 0.95，日期与版本门控拦截 4/4|
|synthetic_fixture|路由与修复桩|条件路由 12/12，故障路由 30/30，越界拦截 45/45|
|live_codex_verified|15 次真实修复请求，合成代码题|14/15 静态复验通过，P50 为 11.187 秒，P95 为 14.953 秒，提示文本节省 59.043%|
|live_codex_verified|6 个合成分镜任务 × 2 臂|两臂聚焦覆盖均为 2/2，背景与禁缩放违例均为 0/4|

R01 在 Windows 回收临时目录时丢失响应，按失败计，未重发。真实分镜实验只评动作 JSON，这批样本未显示两种路由的质量差异。固定向量用于验证融合行为，历史查询的有效分母也不同，不能据此推断线上收益。

## 本地复现

使用受保护的 REST 接口前，通过环境变量 `PERIHELION_API_TOKEN` 配置随机生成的私密令牌，请求使用 `Authorization: Bearer <token>`。未配置时受保护接口拒绝访问，`/health` 仍可探活。MCP HTTP 启用 `--require-token` 时须提供非空令牌。

安装 Python 3.12、uv、Node.js 和 FFmpeg，确保 `node`、`ffmpeg` 和 `ffprobe` 在 PATH 中。各服务在独立终端运行。

```sh
uv sync --locked
# Studio 工作台，浏览器访问 http://127.0.0.1:8797/
uv run python -m perihelion.runtime.studio
# MCP stdio 服务，由 MCP 客户端启动
uv run python -m perihelion.mcp_server
```

离线渲染和 Hyperframes 后端均输出 1920 × 1080 的镜头预览。真实制作需登录 Codex 并配置本地素材和渲染环境。缺少本地 Hyperframes 或 Chrome 时，浏览器端到端测试会明确跳过。

```sh
uv run ruff check src tests
uv run pytest -q
uv run python -m perihelion.evaluation grader-calibration
uv run python -m perihelion.evaluation run-all --output docs/studio-v4.1/BENCHMARK_REPORT.md
```

默认测试和报告不发起模型请求。单独运行 `partial-slots` 或 `clip-rrf` 可复核两组消融。报告使用仓库内冻结数据，原始本地 `评测/` 资产保留在本机。

**可选付费实验**使用已登录的 Codex、只读临时目录和每次 90 秒超时。以下命令以累计 27 次模型回合为上限，包含中断或失败的请求。

```sh
uv run python -m perihelion.evaluation live-codex --confirm-budget --max-calls 27
```

`docs/studio-v4.1/live_codex_results.json` 同时是断点账本。已有完整记录时不会再发请求。重新独立测量前，在单独工作副本中将原记录另存归档，运行后再执行 `run-all` 汇总。不同模型或输入不能混入同一账本。

## 源码导航

|入口|适合审阅的内容|
|---|---|
|[runtime](src/perihelion/runtime/)|宿主权限、会话隔离、工作队列、个人学习库|
|[m4](src/perihelion/m4/) · [card_retrieval](src/perihelion/card_retrieval/)|整卡与节拍检索、候选来源与约束|
|[evaluation](src/perihelion/evaluation/) · [tests](tests/)|评测命令、实验隔离、故障与校准测试|
|[skills](skills/) · [MCP](src/perihelion/mcp_server.py)|角色契约与工具接口|
|[Studio 文档](docs/studio-v4.1/)|基准数据、评测设计与运行说明|
