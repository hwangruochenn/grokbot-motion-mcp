# Perihelion M7 Agent Runtime 运行时交接

2026-12-14 · 适用 [M7 调度契约 v1](M7_RUNTIME_CONTRACT.md)。已实现单组工作流、跨组调度、受限决策、失败恢复和离线实验。先看文末交接，再按需阅读接口。

## 先运行一次

在仓库根目录的 PowerShell 中执行。演示和测试创建临时 SQLite 数据库，需要已有的 FFmpeg 和 FFprobe，默认不联网，不调用收费模型。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m perihelion.runtime
& $py -m pytest tests/test_runtime.py tests/test_runtime_flow.py -q
& $py -m pytest -q
& '.\.venv\Scripts\ruff.exe' check src/perihelion/runtime tests/test_runtime.py tests/test_runtime_flow.py
~~~

演示读取 [motion.v1 样例](m6_example.json)，按全片边界计算 30 fps 下 240 帧，聚焦起点为组内第 186 帧。首次预检成功后模拟缺素材，候选保存在检查点中。重建服务对象后，演示脚本向唯一的测试候选发出模拟用户确认。模拟 M5 返回 revision 2，重新预检并生成测试图，最后模拟 Agent 提议交给人审核。服务本身不会替人选择素材。

预览为 FFmpeg 生成的测试图，检查了视频解码、帧数、尺寸、帧率和时长。聚焦起点来自计划计算，测试图没有复现动效。模拟出口和快照由夹具提供。mock 不能选片、审批或导出。正式后半程仅用临时目录中的隔离协议夹具验证，没有真实成片。

## 代码索引

| 范围 | 文件 | 关键行为 |
|---|---|---|
| M7.1 | service.py、ports.py、__main__.py | 每组独立 Run，命令入队，tick 执行一个步骤，drain 有界推进。未接入的 live 能力阻塞 |
| M7.2 | graph.py | 版本化执行图、依赖检查、就绪集合、任务转换和逻辑步骤引用。同组写入串行，跨组和只读任务可并行 |
| M7.3 | models.py、store.py、service.py | 22 字段 AgentState、命令及回执校验、转换约束、乐观锁、快照、追加事件、尝试租约、命令去重 |
| M7.4 | context.py | 四种上下文、按动作选证据、按已展示资源 ID 加载细节、压缩历史、过滤记忆、预算裁剪、上下文摘要 |
| M7.5 | agents.py、sdk_worker.py | 异步提交、查询、结果、取消。Codex 推送、GrokBot 领取、模拟提供方、失效判断与保守切换 |
| 对接 | api.py | 独立 M8 路由工厂，未修改应用入口、Studio、MCP 服务和依赖配置 |

## M8 和宿主调用

~~~python
from pathlib import Path
from tempfile import TemporaryDirectory
from perihelion.runtime import Runtime

with TemporaryDirectory() as root:
    rt = Runtime(root)
    plan = rt.register_plan(Path("docs"), "m6_example.json", execution="mock")
    s = rt.create({
        "schema_version": "run_create.v1", "command_id": "create-1",
        "project_id": "demo", "group_id": "memory", "segment_ids": ["seg-1"],
        "source_revision": 0, "intent_run_id": 0, "revision": 1,
        "plan_ref": plan.model_dump(), "execution": "mock"
    })
    queued = rt.command(s.run_id, {
        "schema_version": "run_command.v1", "command_id": "preview-1",
        "expected_state_version": s.state_version, "expected_revision": s.revision,
        "op": "preview", "payload": {"width": 320, "height": 180, "fps": 30}
    })
    paused = rt.drain(s.run_id)
    print(paused.wait_reason, rt.store.events(s.run_id))
~~~

宿主指定专用持久目录以跨进程恢复。登记计划只在可信服务端进行。通过 `from perihelion.runtime.api import create_router` 导入，在宿主中调用 `app.include_router(create_router(rt, authorize))`。同步回调 `authorize(request, project_id)` 验证用户的项目权限并严格返回布尔值。请求体中的项目 ID 不能作为授权证据。

路由前缀为 `/api/runtime/v1`。创建和命令返回 202，查询返回 200。冲突的最新版本在 FastAPI 的 detail 对象中。两项 POST 只登记命令，由宿主在独立工作线程或进程调用 `rt.drain(run_id)`。没有隐式后台守护进程。重复 command_id 重放最初响应，当前状态以 GET 为准。

- GET runs/{run_id} 提供状态、可操作命令和事件游标。
- GET runs/{run_id}/events?after=0&limit=100 提供 execution_queued 的任务图、tool_started、checking_started、candidates_presented、revision_created 等事件。以 next_after 递增刷新。等待素材时，按展示候选提交完整 asset_id、sha256、candidate_set_id。
- GET runs/{run_id}/artifacts/{artifact_id} 检查归属和哈希。响应头 X-Execution 区分模拟和真实，X-Artifact-Kind 区分用途。当前按完整文件返回，适用于本地单组验证。
- 本地可用 `rt.store.get(run_id).graph` 查看任务快照。命令执行、搜索和再预览会生成新图版本，旧快照保留。

## 恢复与版本

数据库文件为指定根目录下的 runtime.sqlite3，独立于生产卡库。runs 存最新快照，checkpoints 保存每次状态提交。任务图嵌入快照，attempts 按逻辑 step_id 分组。events 的 delivered 字段承担 outbox，commands 保存幂等响应。文件和数据库不能一起回滚，可能残留未登记的文件，读取仅限已登记引用并重新校验哈希。

- 外部端口在事务外执行。每次尝试分配独立输出目录，重试保留 step_id 和幂等键。旧版或取消后的返回仅记入尝试历史。取消阻止推进，外部进程能否真正停止取决于提供方。
- 重启后先调用 `rt.recover(run_id)`。未领取工作可继续 drain，未过期租约不重复领取，过期或未知结果进入 UNKNOWN_OUTCOME。仅当可信查询 `rt.reconcile_unsubmitted(run_id, lookup)` 根据原 ToolCall 查明 not_submitted 时开放显式 resume。已完成时，可信宿主调用 rt.reconcile_completed(run_id, lookup)，按原调用返回完整 ToolResult。重查版本、依赖和产物后才推进，原观察保留，reconciled 另存核验结果。
- Limits 支持累计执行时间、已知用量和传输重试上限。工作线程超时会停止等待并进入 UNKNOWN_OUTCOME。端口仍须自行中止外部操作，Python 无法强制撤销已提交的副作用。费用未知保留 null。仅显式注入 HybridPolicy 才可触发自动修复。

## M5、M6 和 Agent 适配器

`Runtime(root, live=Ports(...))` 显式注入可信端口。Planner.apply、Renderer.render 和 Asset.search 接受 ToolCall 并返回 ToolResult。M5 调用中的 expected 来自命令校验后的 revision。新版本取自返回计划。模拟编辑支持样例的“回弹减半”和恢复历史版本。真实 M5 需要适配 Edit、Restore 和素材重绑。legacy.M5Approval 仅封装本地 approve，resolve_review 由宿主把选定预览与计划哈希映射到已审核目录和 1 至 3 的整数选项，真实审批凭据仍须独立核实。M6 旧 CLI 不满足预检和正式回执要求。motion.v2 需要宿主注入 validate_plan，缺失时拒收。

live 使用 dependencies(state, plan) 校验来源、锁和所有实际绘制输入，返回含 style、components、assets、base、captions 的可序列化哈希清单。approval_verified(state, evidence) 需根据 M5 真实审批记录校验审批输出或批准文件引用。宿主负责校验来源真实性及正式素材资格。未注入这些能力时不放行。现有模拟工具不可直接注入 live。组件申请只能提交到受信任的开发端口，M7 不发布未验收代码。

~~~python
from perihelion.runtime.context import ContextBuilder
from perihelion.runtime.agents import AgentRouter, MockAgentAdapter

async def ask(rt, run_id):
    ctx = ContextBuilder(rt).build(run_id, "review", "检查当前预览", ["ask_user"])
    mock = MockAgentAdapter(rt.store, {"action": "ask_user", "reason": "等待创作者选择"})
    router = AgentRouter(rt.store, mock=mock)
    job = await router.submit(ctx, "review-once")
    return router, job
~~~

在持续运行的事件循环中调用 await router.get_status(job)、get_result(job)、cancel(job)。建议仅含 action 和 reason。运行版本变化使建议过期。对开发任务用 previous_jobs 明确携带同一运行、同一版本的先前建议，当前采用本地摘要延续会话，未复用远端原生线程。

- CodexAdapter 默认懒加载可选 openai_codex，支持以 backend="cli" 和 binary 指定本机程序。仅处理建议，当前未开放源码写入或工具执行授权。采用只读设置与临时目录，需宿主保证本地客户端权限、登录及工具隔离。没有安装 SDK、修改依赖、读取登录令牌或发起真实模型请求。SDK 和 CLI 真实登录调用、额度识别仍待联调。参考 [Codex SDK](https://developers.openai.com/codex/sdk)。
- GrokBotAdapter 提供 pending(project_id)、claim(job_id)、report(job_id, lease, answer) 和 fail。任务存于本地 agent_jobs。尚未向 MCP 或公网发布接口，宿主接入时需在领取和回传前独立核验项目及调用者授权。现有 Pinggy 连接不会自动唤醒 GrokBot。
- 默认关闭跨提供方转交。allow_pull=True 时，仅在确认 Codex 未提交后，由 get_status 轮询将同一任务切到领取队列。超时、租约到期、未知结果都不会自动切换。外部适配器不对接付费 API。

## M9 与 M10

M9 使用 `rt.store.flush(sink)`。sink.append(event) 返回匹配的 event_id 和 accepted=true，重复事件也应确认。失败保留在本地，恢复后重新 flush。原始反馈意见只留在本地 feedback 表，M9 收到摘要。按 execution 隔离统计。

M10 通过 Ports(memory=...) 提供 retrieve(query)，ContextBuilder.build 的 valid_memory(record, state) 回调检查来源与适用性。无验证器时不注入。仅使用当前项目或有效全局范围的已确认记录，失败降级为空并标记 degraded。ctx.audit() 提供本次上下文指纹及使用记录供后续追踪。默认预算按 UTF-8 字节保守估算，可注入 measure 使用真实分词器。仅裁剪可选证据，必需信息超预算直接报错。


## M7.1–M7.5 历史基线

- M7 专项 39 项通过，全仓共 165 项通过，Ruff 检查通过。
- 演示观测顺序为 awaiting_review（asset_confirmation）、preview_ready（revision 2）、模拟建议 ask_user。没有自动审批。
- 回归覆盖同命令并发重放、版本冲突、迟到结果、租约过期、未知副作用、取消、M9 补投、记忆降级、非法路径、坏视频、错误回执、批准后依赖变化、Codex CLI 替身以及 GrokBot 领取防重。
- 隔离测试结果不能用来推断真实模型的规划质量、Plus 额度、远程服务可用性或渲染效果。


## M7.6 起的实现和联调顺序

在根目录用 PowerShell 运行，均不需要启动 Studio、连接 MCP 或调用模型。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m perihelion.runtime.lab
& $py -m perihelion.runtime
& $py -m perihelion.runtime.legacy
& $py -m pytest tests/test_runtime.py tests/test_runtime_flow.py -q
~~~

第一条命令跑两组对照，输出每个事件的序号、计划版本、事件名和工具或决策。第二条看素材确认和进程重建。第三条会在系统临时目录生成真实的 M6 样例，打印目录并保留 process.log、render/manifest.json、render/preview.mp4 和 compatibility.json。测试目录独立于生产库。

### 从一次失败理解混合规划

样例从已批准的 v1 开始，先模拟用户要求将 a2 回弹减半。模拟 M5 分配 v2，回弹幅度从 0.06 变为 0.03。模拟渲染器在 v2 注入 LAYOUT_OVERFLOW。这条诊断只用于测试控制流，没有实测画面越界。

1. 普通请求由 planning.compile_template 生成预检和预览两个有依赖的节点。每次用户编辑、重新规划会生成独立 plan_id，plan_version 标识执行图版本。M5 revision 标识创作内容，state_version 标识状态快照。
2. 观察来自工具回执。service._failure 优先检查人审和锁，再处理未知路由、重复失败、素材、组件、规划和渲染错误。多条诊断保留在 attempts，M9 仅接收摘要。
3. 复杂任务由 policy.HybridPolicy 判断是否满足已知模板。只有 proposed、无 issue、目标明确、允许局部处理且没有相关锁的单个回弹越界，才为模型开放 suggest_edit 和 ask_user。模型不能指定路径、执行命令、放宽锁或选择审批。
4. ask_user 分支停在 v2，共 3 次工具尝试。suggest_edit 分支由宿主提交修改，verify_patch 检查整份返回计划只变了目标幅度和版本。模拟 M5 返回 v3，幅度 0.015。再次预检和预览后共 6 次工具尝试，消耗 1 次修正预算。没有自动选片。
5. 实验层 compile_local 允许最多 8 个节点，只支持组件、素材、时间和布局检查。统一经过 ExecutionPlan 的重复 ID、未知依赖和环校验。Scheduler.inspect 对独立检查并发执行。调用方必须把项目、执行模式、计划哈希及依赖版本放入 scope，才能安全共享同一读操作。实验图未接入自动写入流程。

Python、Pydantic 和 SQLite 已覆盖本地单进程调度所需的校验、事务和恢复。当前每组同时只有一个写步骤，串行提交能避免两个编辑用同一 revision 竞争。若以后需要跨机器任务队列或长时间并发分支汇合，再评估引入工作流框架。

### 调度与接入

~~~python
from perihelion.runtime.scheduler import Scheduler
from perihelion.runtime.policy import HybridPolicy, ComponentResolver
from perihelion.runtime.agents import AgentRouter, CodexAdapter
from perihelion.runtime.assets import AssetInbox
from perihelion.runtime.bridge import register_runtime_tools

async def advance_project(rt, project_id, run_id, router):
    scheduler = Scheduler(rt, capacity={"render": 1, "codex": 1})
    return await scheduler.pump(project_id, foreground=run_id,
                                policy=HybridPolicy(router=router))
~~~

在持续运行的宿主中复用同一 Scheduler 实例。在 M8 新命令、启动恢复、外部回传后调一次 pump。每次默认最多推进每组 32 步，触顶后可再次调用。单次调用返回本次检查的运行状态。人审等待不占工作线程。资源上限按实例生效，不提供分布式限流。队列状态由 SQLite 快照恢复，优先级和正在进行的只读合并只保留在进程内。

| 接口 | 宿主职责与降级 |
|---|---|
| planning.TOOLS | 每个模板绑定输入模型、端口、资源池和超时。用户命令先查 next_actions 和版本，模型只能提建议。functions.function_invoker 可将异步模型调用接到单一 choose_action 函数，拒绝越权动作和多余字段 |
| AgentRouter | 显式注入 CodexAdapter。无提供方时默认停下。allow_pull=True 仅在未配置 Codex 或已确认未提交时转交 GrokBot，未知结果不切换。按同一状态版本和尝试去重 |
| bridge.register_runtime_tools(mcp, router.grok, authorize, assets=inbox) | 外部 MCP 宿主须从已认证会话得到唯一项目 ID。暴露任务列表、领取、回报、失败以及可选素材接口。未挂载到共享服务，未启动隧道 |
| assets.AssetInbox(rt, verify_candidate) | 注入 live 的 asset 端口。GrokBot 用 job_id 作为 candidate_set_id，回报最多 12 个候选。宿主按项目、素材 ID、哈希及许可验证，M8 等待人工确认。素材内容和预览地址由宿主目录提供 |
| ComponentResolver(lookup, compose, request) | 前两个回调按顺序检查已验证能力及组合方案，必须明确返回布尔值。两者均否时由可信 M5 工厂生成 component_request.v1 并校验归属，交给 Component.request。回执需匹配 request_id。命中已有能力时等待 M5 重绑，已提交申请后等待人工验收和 M5 新版本 |
| M9 / M10 | 用 store.flush 补投事件。给 HybridPolicy 传 valid_memory 才启用记忆核验。上下文指纹、使用过的记忆 ID 和降级原因随 decision_recorded 记录。lab.trace(rt, run_id) 可读取不含媒体的本地事件摘要 |

### 预算、故障与真实边界

- 默认每步一次传输重试，每组两次内容修正，工具默认 60 秒，累计执行时间默认 600 秒。相同错误、目标和参数再次出现时停下。用户等待时间不计入执行预算。工具按已报告用量累计，无法阻止第三方在单次调用中超支。对无法强制限额的真实模型，配置 Token 或费用硬上限后自动决策会停在 UNMETERED_AGENT。
- 遇到 UNKNOWN_OUTCOME 先用原幂等键核对提供方。可信的已完成结果走 reconcile_completed，明确未提交才可走 reconcile_unsubmitted 再由用户 resume。提供方无法核实、依赖漂移或回执不匹配都不能重提。取消使迟到结果失效。
- 旧版 M6 样例真实运行得到 960×540、30 fps、240 帧、8 秒。第 186 帧来自计划时间换算，未进行视觉识别。缺少 render_result.v1、snapshot_sha256 和 actual_exit_state，兼容探针明确返回 blocked。LegacyRenderer 不支持 preflight 和 export，普通预览会在预检停下。独立探针仅用于验证 CLI。
- 当前不具备真实模型质量、M5 素材重绑、组件生产发布、M6 严格导出或 M8–M10 线上联调结论。M7 未修改其他模块、共享入口或生产库。真实模型、付费调用及公网服务默认关闭。


## 12 月 15 日 03:00 北京时间续写交接

12 月 14 日全仓 pytest 187 项通过。合并一处等价嵌套条件后重跑 M7 专项 61 项全部通过，Ruff 检查和格式检查均通过。新代码和文档保留在原工作区，未提交、未推送。并行开发可能改变全仓用例数。先核对 git status 和最新文档，保留其他会话的变动。

1. 先跑 runtime.lab 和专项测试，重点读 test_hybrid、test_pull_resume、test_asset_inbox、test_reconcile_preview、test_artifact_gate。两个实验的共同起点为 v2，分叉点是 decision_recorded。
2. 复核 M5、M6 是否新增正式端口。优先接入真实 M5 编辑和素材重绑、M6 预检与严格回执，只有现有端口确实可用时才接入。沿用原始输入字节哈希。当前核验采用 manifest.sha256，若 manifest 提供 size、fps、frames 会与请求和计划复核。组件、样式、素材和审批真实性仍由宿主的来源验证器负责。
3. 如生产端口仍未到位，优先做离线故障注入，包括多个并发调度器之间的资源竞争、失联后恢复、记忆撤销与候选失效、跨尝试回执串用。检验同一目标反复越界时预算能否终止循环。短期保留只读实验 DAG，避免自动开放写操作。
4. 真实 Codex、GrokBot、MCP 和发布链路均需独立联调。保留模块边界及 mock/live 隔离，记录可复现命令和实测结论。不要把仅靠夹具通过的测试标成真实交付。

