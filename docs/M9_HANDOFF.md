# Perihelion M9 交接｜数据记录、Langfuse 与评测

2026-12-15 · 设计与开发交接。下文明确区分当前实现和建议新增接口。第一期目标是从一次最终导出追到每个分镜的原始候选、人工修改、渲染尝试及实际成本。

## 1. 先用一个问题理解 M9

某段口播第一次推荐 A，用户换成 B，看过两版后又选回 A，最终整片只保留 A 的入场动作。下次该奖励谁？

- M8 记录 A 和 B 的曝光、选择、撤销和最终锁定。只返回给浏览器的候选不能自动记作已看。
- M7 记录每次执行、重试和失败。M9 将记录关联起来。Langfuse 适合定位哪次调用慢、哪一版提示词失败、哪组实验更优。
- 合成 Agent 提交带分镜版本和动作来源的整片清单，经本地验证和用户确认后写 export_committed。A 只获得入场动作的采纳证据。B 的尝试仍可查，不能据此判断用户讨厌 B。
- M10 可以依据证据提出有适用条件的候选偏好。用户确认后方可跨项目使用。M9 不自行写长期偏好或直接更新 Bandit。

## 2. 代码入口与现状

从仓库根目录 E:\aphelion\perihelion 开始。先读 CREATOR_AGENT_ROADMAP_V3.md 的 M8–M10、docs/M7_RUNTIME_CONTRACT.md、docs/EVAL_PLAN.md。

| 位置（相对 src/perihelion） | 已有 | M9 需要补齐 |
|---|---|---|
| runtime/creator.py、creator.html | 当前 8797 首页，/jobs 系列接口，job.json，分段日志、手工换卡和预览拼接 | 编辑前保留旧版本、操作意图、真实曝光和持久标识 |
| runtime/pipeline.py | 语速估时、M2 分析、M3 召回、M4 排名 | 保存模型/索引/候选快照与失败信息，区分词组、本地原版向量、增强版向量 |
| projects/intent_analysis.py | 分段、抽取、改写与尝试记录 | 逐次记录 usage、耗时、校验错误与降级，避免只看最后一次成功 |
| m4/pool.py、m4/rank.py | Snapshot、RRF、局部区间、baseline、qwen3-rerank、qwen-plus | 对同一候选池比较排序，保留未曝光候选及重排降级状态 |
| motion/planner.py、runtime/creator.py | 三案、编译预检、逐段渲染 | 分开记录模型生成、校验通过、展示、人工选择和实际使用 |
| runtime/models.py、store.py、service.py | run_event.v1，events(run,seq,id,body,delivered)，Store.events(run,after,limit) | 复用已有事件。保留 M7 自己的投递标志，用独立消费游标 |
| feedback.py、review_sessions.py、eval_runner.py、blind_eval.py | 旧版差异反馈、评测与盲测 | 复用指标与样本，保持旧 API 行为；旧奖励不能再次计入 |
| runtime/api.py、api.py | 运行时路由工厂与旧 Studio 服务 | 与当前 /jobs 服务分开核对实际挂载；不要只修改旧页面 |

**身份风险。** 当前文字预览 Context 使用 project_id=demo，组号按 g0、g1 编排，M7 运行库按分镜新建。motion/preview.py 的无底片分支依赖 demo。先建映射，禁止直接把 demo 当全局项目，或直接替换该字段导致预览失效。旧 job.json 只有最后状态时标记 legacy_snapshot，无法恢复的曝光、编辑过程、用量一律 unknown。

## 3. 先与 M8 和 M10 约定边界

下列是建议 v1，尚未在主服务实现。M9 负责独立包 src/perihelion/observability/、测试和接口文档。M8 负责页面及调用点。M7 保持现有 RunEvent，M10 只读已核验证据。共享文件由一个集成负责人改动。先发布样例 JSON、Pydantic 模型、无网络假实现，再各自并行。

| 标识 | 约定 |
|---|---|
| project_id、job_id | 同一作品跨轮稳定；首版可将旧 job.id 映射到项目，复制项目另记 parent_project_id |
| workflow_run_id、run_id | 一次创作执行与每个 M7 子运行分别编号。暂停继续保留执行 ID，重新实验另开 |
| segment_id、group_id | 稳定 UUID 与渲染分组分开；拆并记录 parent_segment_ids 和源字幕范围 |
| revision_id、parent_revision_id | 每次实质变更追加版本。保留原始模型输出、人工补丁、生效值、锁和操作者 |
| candidate_id、artifact_id | 候选按 retrieval_id + 候选局部 ID 唯一。原卡 UID、内容哈希、动作区间和模式必存。产物以 ID、相对路径及 SHA-256 定位 |
| event_id、attempt_id、experiment_id | 事件去重、实际调用重试、实验批次分别标识。UTC 时间与来源序号共存 |

建议 Studio 事件示例。M7 原事件保留原样，通过 link 表关联，勿伪造 M7 的 seq。

~~~json
{
  "schema_version": "studio_event.v1",
  "event_id": "ev_27", "project_id": "p1", "job_id": "j1",
  "workflow_run_id": "w1", "segment_id": "s2", "revision_id": "r3",
  "parent_revision_id": "r2", "actor": "user", "type": "reference_attached",
  "at": "2026-12-15T01:15:10Z",
  "payload": {"retrieval_id":"ret1","from":"C01","to":"C03","mode":"partial","action_indices":[1,2],"reason":null}
}
~~~

事件至少覆盖 project_created、segment_revised、intent_corrected、retrieval_completed、candidate_viewed、reference_attached、revision_created、preview_selected、plan_approved、assembly_requested、assembly_failed、export_verified、export_committed、export_revoked。后台自动默认、用户明确选择分开。未给原因保存 null，模型推测单列，禁止当作用户原话。

## 4. 本地数据层

建议 SQLite 独立 data/observability.db，WAL、外键、busy_timeout、迁移版本。保留原卡库只读。媒体与大 JSON 作为不可变文件引用，禁止导出绝对私有路径。

- projects、segments、revisions、artifacts、exports 保存状态与血缘。revision 只追加，采用指针可变化。
- events(event_id PK, source, source_run, seq, at, type, actor, payload_json)，对有序来源设唯一键 (source, source_run, seq)。另存 run_links、consumer_cursors。
- retrievals、candidates、exposures、decisions 分开存。记录 semantic/structure/beat 原始排名、RRF、时长因子、重排分数、模式和实际借用索引。
- calls(attempt_id PK, trace_id, observation_id, parent_id, model, prompt_rev, latency_ms, usage_json, cost, currency, price_version, status, error_class)。区分缓存、网络、渲染与等待人工。
- datasets、cases、experiments、scores、outbox。保存数据集版本、代码版本、模型版本、索引清单、配置哈希。重放与真实重跑分栏。

写入策略：同库业务变更、事件和 outbox 用短事务。现有 job.json 与不同 M7 SQLite 无法跨库原子写入，先保留每版不可变快照和事件 ID，再幂等采集、核对缺口。消费页持久化成功后才推进 next_after。SQLite 锁、断网、重复投递和进程重启均需测试。外部发送不持有数据库锁。采集缺口必须可见，证据不完整的记录禁止进入 M10。

建议只读接口 GET /m9/projects/{id}/runs、GET /m9/runs/{id}/timeline、GET /m9/segments/{id}/revisions、GET /m9/experiments/{id}/metrics。写接口 POST /m9/events 校验来源、版本和幂等键。export_committed 仅允许可信后端核验后生成。M10 按游标读取已确认且未撤销的清单和证据链。

## 5. Langfuse 接入与研究路线

先在本机用虚构数据发送一条 Trace，看懂下面四个层次，再接真实调用。业务事实以本地账本为准。手机或浏览器只从后端读脱敏摘要，不接触密钥。

| Langfuse 对象 | Perihelion 映射 | 看什么 |
|---|---|---|
| Session | 匿名化 project_id | 同一作品跨轮修改 |
| Trace | 一次 workflow_run_id | 从启动到本轮完成、失败或暂停的执行路径 |
| Span / Generation | 模块、工具步骤 / 每次实际模型调用 | 父子关系、耗时、输入输出摘要、模型、Token、错误 |
| Score | 绑定 Trace 或具体 Observation | 技术通过、人工评价、最终采用是不同指标 |
| Dataset / Experiment | 冻结样本集 / 新一轮策略实验 | 固定输入、对照变量、逐例比较和回归 |

建议把 Langfuse Python SDK 作为可选依赖，先在隔离环境固定并测试一个 v4 版本；下列演示只使用虚构数据，不是仓库已部署的服务。自托管优先考虑官方 Docker Compose，核对本机资源和数据保留策略；Cloud 需先确定区域及可外发内容。无配置时应用继续运行。

~~~powershell
# 仅在准备试用时执行。与项目 .venv 隔离。
.\.venv\Scripts\python.exe -m venv .venv-langfuse
.\.venv-langfuse\Scripts\python.exe -m pip install "langfuse>=4,<5"
~~~

在后端进程中提供 LANGFUSE_PUBLIC_KEY、LANGFUSE_SECRET_KEY、LANGFUSE_BASE_URL。值取自自己的项目，不能写在前端或仓库。建议另加项目自定义开关 PERIHELION_LANGFUSE_ENABLED，默认关闭。现有 Settings 不一定加载这些字段，显式配置并测试。Git 忽略本地环境及数据库。

~~~python
from langfuse import get_client, propagate_attributes

client = get_client()
try:
    with client.start_as_current_observation(name="studio.run", as_type="span") as root:
        with propagate_attributes(session_id="demo-project", tags=["synthetic"]):
            with client.start_as_current_observation(name="m4.rank", as_type="span") as step:
                step.update(input={"pool_size": 10}, output={"selected": "C03"})
            root.update(output={"status": "review_requested"})
finally:
    client.flush()
~~~

首次检查：控制台看到 demo-project、studio.run 和 m4.rank 的父子关系。示例未调用千问。实装时额外要求如下。

1. 以 M2 分段、每段抽取、每段改写为独立调用。M3 区分三路召回和实际 embedding 请求，批量请求只计费一次。M4 记录重排方法和 fallback。M5 记录方案编号及校验失败。M6/M7 记录预检、渲染、恢复、等待和合成。
2. 线程池显式传递上下文，每个任务独立复制，异步工作者持久化关联 ID。暂停数小时不保持请求或长事务。重启恢复用关联字段连接后续 Trace，保留逻辑 workflow_run_id。
3. 在本地先保存 trace_id、observation_id。用户最终导出后再用 SDK create_score 关联原始运行。撤销追加反向证据并重算，不能覆盖本地历史。
4. 实时 SDK 自动上报和本地 outbox 补发需有去重方案。同一调用只走一条主路径。补发使用稳定标识、原时间与脱敏摘要；有界退避、失败队列、手工重放。不能假设 SDK 入队等于远端已入库。
5. 默认外发白名单仅含匿名 ID、阶段、数量、模型、版本、耗时和归类错误。禁止原文、提示词正文、模型原始回答、密钥、请求头、私有 URL、绝对路径、音视频。避免自动装饰器捕获完整参数。SDK 缺失、认证失败或服务不可用不能阻塞创作。

### 官方资料

- [Python SDK 参考与方法签名](https://python.reference.langfuse.com/langfuse)
- [上下文和元数据](https://langfuse.com/docs/observability/features/metadata)
- [自托管及架构](https://langfuse.com/self-hosting)
- [Docker Compose 部署](https://langfuse.com/self-hosting/deployment/docker-compose)
- [评测文档入口](https://langfuse.com/docs/evaluation/overview)

## 6. 第一批评测

先冻结已有的 15 条盲测口播和审阅状态，再单独加入真实创作案例。未审样本不得当负例。按原视频或项目分组拆分，防止同源泄漏。局部复用与整卡分开。所有结果显示分子、分母、未知数和样本量。

| 问题 | 口径 |
|---|---|
| M2 切段好吗 | 有人工边界时报告 Boundary F1，预先规定时间容差和一对一匹配；估时字幕优先用字幕边界。另报用户改动段数及降级率 |
| M3 有没有找到 | 有完整相关集才算 Recall@K。只有一个可接受目标时用 Hit@K；未判断单独统计。局部比较源卡和动作区间重叠 |
| M4 排得好吗 | 固定 Snapshot，比 Top-1、MRR、nDCG@5 和最终采用；按已展示且有最终判断的段计算采纳率。模型失败单列 |
| M5/M6 能执行吗 | 首轮可编译段数 / 发起编排段数；首次预检通过率、首次渲染通过率、最终人审通过率分开 |
| M7 修复有效吗 | 已恢复可验证任务 / 进入可恢复失败的任务。自动与人工恢复分开。报告重试次数、P50/P95 和等待时间 |
| 费用如何 | 汇总实际尝试含失败及重试，按模型定价版本估算。未知用量标 unknown，分别列币种。订阅额度无法由 Token 精确推导 |
| 整片是否可交付 | 对已提交合成任务检查段落覆盖、轨道、时长、解码、版本、音画同步、用户确认与最终导出 |

实验顺序：先比较原始索引和改写索引，保持同一 M2 输出；再固定候选池比较三种 M4 方法；最后独立开关 Memory 和 Bandit。默认两者关闭。回放历史响应不计作新模型效果。保存失败案例、期望、修复提交和回归结果。

## 7. 与整片合成 Agent 的交付约定

M8 提供 assembly_request.v1。Agent 仅负责读取已锁定内容、调用受控合成工具、校验和返回 assembly_result.v1。M9 保存请求、尝试、失败、导出和撤销事件。清单字段详见同目录 M8_AGENT_PROMPT.md。无用户确认、版本不符、哈希失效、缺轨或只产生预览时，禁止记最终采纳。已导出后继续编辑创建新版本，旧成片记录保留。

## 8. 可直接分配给 M9 开发 Agent

只负责 M9。先读本文和上列代码，检查 git status，保留并行改动。按以下顺序交付可运行代码、迁移、测试、说明和样例，不改卡库与原始视频，不开启付费请求。

1. M9.1 建立事件契约、独立 SQLite、幂等采集、运行映射和只读时间线。用两个同为 demo/g0 的项目证明不串数据。
2. M9.2 加入版本差异、候选曝光和导出证据。测试选 A→改 B→撤销→导出 A、仅预览、旧版本迟到、局部采用、重复导出和撤销。
3. M9.3 实现可关闭的 Langfuse 适配器、脱敏测试和断网重试。用假客户端检查 Trace 结构。真实服务仅在显式配置后做虚构样本冒烟测试。
4. M9.4 支持冻结样本、离线回放、基线报告和失败集。输出 JSON/CSV 与可供 M8 使用的摘要 API。对未知、缺失和空分母给出明确结果。
5. M9.5 提供 M10 只读证据接口，验证未导出、撤销和未确认偏好不会成为长期记忆。交付时列出实际跑过的测试、尚未联网验证的部分和需要集成负责人接入的调用点。
