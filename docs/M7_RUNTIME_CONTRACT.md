# Perihelion M7 调度接口契约 v1

2026-12-14 · 交给 M7 开发会话。M8、M9、M10 可以据此写独立适配器。本文定义待实现接口，示例均为测试数据。

## 先跑通一组，再接全片

第一条可验收路径是导入 M5 的一组计划 → 预检 → 请求预览 → 缺素材暂停 → 用户确认候选 → M5 生成新版本 → 再预览 → 人工批准 → 导出并核验 → M9 留痕 → M10 产生待审核候选。M6 没就绪时用注入的测试适配器跑通流程，模拟结果不能成为真实批准依据或正式导出。

先读 [M6_TO_M5](M6_TO_M5.md)、[M6_FROM_M5](M6_FROM_M5.md)、[Roadmap V3](CREATOR_AGENT_ROADMAP_V3.md) §1.5、M7–M10，以及 src/perihelion/motion/schemas.py、motion/review.py、render/__main__.py。M5/M6 已有协议优先。当前本地 Render 为 motion.v1，Change.expected 是 M5 乐观锁。motion.v2、component_request.v1、capabilities.v1、render_result.v1 是约定格式，需检查实际可用性。

**M7 独占写入范围** 为 src/perihelion/runtime/、tests/test_runtime*.py、tests/fixtures/runtime/、docs/M7_IMPLEMENTATION.md。先查 git status，保留其他会话改动。不修改 M1–M6、Studio、共用入口、依赖配置或生产库。提供独立可导入服务、路由工厂和离线演示入口。首版用现有 Pydantic 与 SQLite，测试使用临时目录。现有同名模块先核查再复用。

## 1. 统一身份和版本

- JSON 使用 UTF-8，时间戳为 UTC RFC3339，时长为非负整数毫秒。ID 是非空字符串，source_revision、intent_run_id、revision、state_version、seq 是非负整数。字段默认必填，? 表示允许 null。命令拒绝未知字段。相对路径只能解析到已登记的项目或本次输出目录内。
- 一个 run_id 管一个连续画面组 group_id，可关联多个 segment_ids，允许多次修改。项目内由 project_id + group_id + revision 定位 M5 不可变计划，附 source_revision、intent_run_id、plan_sha256。revision 由 M5 返回，不由 M7 推算。state_version 是 M7 状态锁，每次成功写入状态加一。seq 是每个 run 内从 1 递增的事件号。
- command_id 标识一次用户意图，step_id 标识一次逻辑调用，attempt_id 标识一次实际尝试。传输重试换 attempt_id，保留 step_id 与幂等键。改参数或换版本创建新 step。文件引用 Ref 为 {artifact_id,sha256,kind}，哈希为文件原始字节的 64 位小写十六进制。客户端不提交任意命令、路径或可执行代码。

## 2. M8 → M7 命令与查询

以下是待实现的相对路由，统一前缀 /api/runtime/v1。服务方法与 HTTP 层共享校验。创建和命令返回当前 AgentState，异步工作返回 202，纯查询返回 200。

| 路由 | 输入及返回 |
|---|---|
| POST /runs | 下方创建体。plan_ref 指向已登记 M5 计划，校验哈希、项目和版本。run_id 由服务生成 |
| GET /runs/{run_id} | agent_state.v1 |
| POST /runs/{run_id}/commands | 下方命令体。版本冲突 409 并返回最新 state_version、revision，非法输入 422，未知运行 404 |
| GET /runs/{run_id}/events?after=0&limit=100 | {items: RunEvent[],next_after: int}，只返回 seq 大于 after 的事件，升序，空页保留游标 |
| GET /runs/{run_id}/artifacts/{artifact_id} | 校验项目归属、访问权和可用性后返回文件。参考片和预览必须标注不同 kind |

~~~json
{"schema_version":"run_create.v1","command_id":"create-01","project_id":"demo","group_id":"memory","segment_ids":["seg-1"],"source_revision":0,"intent_run_id":0,"revision":1,"plan_ref":{"artifact_id":"plan-1","sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","kind":"plan"},"execution":"mock"}
~~~

~~~json
{"schema_version":"run_command.v1","command_id":"cmd-02","expected_state_version":1,"expected_revision":1,"op":"preview","payload":{"width":960,"height":540,"fps":30}}
~~~

创建后 state_version=1。execution 为 mock 或 live，运行内不可切换。mock 与 live 的产物、事件和统计隔离。相同项目创建请求按 project_id + command_id 去重，其余按 run_id + command_id。先查幂等记录，再检查版本。相同内容重放原响应，换内容复用 ID 返回 409。M8 不直接写库。

| op | payload | 效果 |
|---|---|---|
| preflight / preview / export | width、height、fps，均为正整数 | 先核验来源、计划和锁。export 仅针对当前已批准版本 |
| edit | instruction、action_ids[] | 交 M5 局部修改，映射 expected_revision 到 Change.expected。多义时等待用户定位 |
| restore | revision | M5 从历史产生新版本，保留旧记录 |
| confirm_asset | asset_id、sha256、candidate_set_id | 仅接受已展示候选，持久化用户确认，交 M5 重新绑定 |
| select_preview | artifact_id | 仅选当前版本已检查的真实预览，不自动批准 |
| approve | artifact_id、plan_sha256 | 核对已选预览和来源，调用 M5 正式审批并保存其返回的批准计划 |
| feedback | human_feedback.v1 | 仅记录意见，不隐式改计划或批准 |
| resume / cancel | 空对象 | 解除已解决的等待或取消。取消后不得复活 |

AgentState 字段为 schema_version=agent_state.v1、run_id、project_id、group_id、segment_ids、source_revision、intent_run_id、revision、plan_ref、execution、state_version、status、step_id?、attempt_id?、wait_reason?、next_actions[]、last_seq、budget、latest_success?、selected?、approved?、exported?。后四项非空时均为 {revision,ref:Ref}。approved.ref 指向 M5 批准文件。budget 为 {repairs_used,transport_retries_used,elapsed_ms,tokens?,cost_usd?}，未知用 null。

编辑版、成功版、选定版、批准版、导出版分开。编辑后旧预览可回看，选定和批准失效。审批前冻结预览所用计划、样式、组件、素材、底片与字幕哈希。审批后允许 M5 改审批元数据，重新比较实际绘制输入，内容变化须重新预览。过期返回只入历史，不覆盖新状态。单组导出成功不代表全片已采用。

## 3. M7 → 工具与 M6

M7 在 runtime 内提供可注入端口。Planner.apply(change)、Asset.search(query)、Component.request(request)、Renderer.render(job)、Events.append(event)、Memory.retrieve(query)。接口可用假实现替换，未接入能力返回 blocked。M7 负责选择工具、授权、限额与恢复。模型只能建议白名单动作，不得直接执行任意代码或跳过人审。

ToolCall 为 {schema_version:"tool_call.v1",run_id,step_id,attempt_id,idempotency_key,tool,revision,timeout_ms,input}。ToolResult 为 {schema_version:"tool_result.v1",run_id,step_id,attempt_id,status,output,error,usage}。status 取 ok / blocked / failed / unknown，error 可空，否则为 {code,message,retryable}。usage 为 {elapsed_ms,tokens?,cost_usd?}。unknown 只用于外部副作用未确认，先查请求状态再决定是否重试。

Renderer 的 input 为 {run_id,attempt_id,mode,width,height,fps,plan_ref,style_ref?,project_ref?,snapshot_ref?,output_dir}。mode 取 preflight / preview / export。M7 分配独立目录，适配器解析引用。output 原样承载 render_result.v1，禁止给严格计划或回执追加 mock 字段。实际 v1 CLI 缺少快照或结构化回执时保留原始 manifest，明确报告缺项，不伪造成功。M7 不绑定 Hyperframes、GrokBot、Docker 或特定模型。

~~~json
{
  "schema_version":"render_result.v1","run_id":"run-8","attempt_id":"try-1",
  "project_id":"demo","group_id":"memory","revision":1,"mode":"preview",
  "status":"blocked","artifacts":{},"actual_exit_state":null,"snapshot_sha256":null,
  "diagnostics":[{"code":"MISSING_ASSET","action_id":"a1","asset_id":"bg-01","actual":null,"expected":"confirmed image","local_fix":true,"hint":"查找候选并等待确认","route":"asset"}]
}
~~~

严格按 M6_TO_M5 §5 验证身份、模式、状态、产物和出口。needs_review 仅预检，preview 只允许 issues 为空的 proposed / approved，export 只允许 issues 为空的 approved，且必须有真实审批记录。成功预检无需视频。成功渲染检查文件存在、路径、哈希、解码、分辨率、帧率、时长及出口，不能只看进程退出码。组帧数为 F(end_ms)−F(start_ms)，F(t)=floor((t×fps+500)/1000)。

| route | 调度行为 |
|---|---|
| asset | GrokBot 搜候选后 awaiting_review，禁止自动采用第一项 |
| component | 查已验证组件、尝试组合、必要时提交 component_request.v1。未验收前 blocked |
| planner | 向 M5 提交局部修正建议，保留锁。新计划重新预览 |
| review | 等待用户决定，锁冲突和审批缺失不可自动放行 |
| renderer | 保存故障证据，按预算重试可恢复错误，产物无效不得发布 |

多条诊断完整保留，遇审批或锁冲突优先停下，未知 route 进入 blocked。local_fix 只表示可局部处理。

## 4. 状态机与恢复

导入有效计划后 planning → rendering → checking → preview_ready → accepted → rendering → checking → exported。accepted 仅由真实 M5 审批产生。预检成功返回原稳定状态。异步步骤允许进入 repairing、awaiting_review、blocked 或 cancelled。仅明确用户动作或已核实依赖恢复可继续。cancelled、exported 终止当前运行，重导出另建运行。模拟成功仅到 preview_ready 并展示模拟标识，正式后半程用隔离测试夹具验证。

SQLite 在调用前短事务写 started、输入摘要和租约，调用结束同一短事务写观察、检查点、状态、待投递事件。外部调用不占写事务。重启按租约、幂等键和已有产物核对。取消或版本变化后迟到结果不得推进运行。每组默认内容修正两次、每步传输重试一次，连续两次同错误签名暂停。签名含工具、错误码、目标和参数摘要。总时限、Token 与费用上限可配置。不得悄悄发起付费请求。

## 5. M7 → M9 事件，M10 记忆

RunEvent 按下例字段发布。M7 维护事务内 outbox，M9 按 event_id 去重，按 run_id + seq 排序。接口 Events.append(event) 返回 {event_id,accepted}，重复确认也算已接收。断线不阻塞创作，恢复后补投。事件仅含必要摘要与引用，密钥、令牌、完整媒体和敏感路径不得发往外部追踪系统。

~~~json
{"schema_version":"run_event.v1","event_id":"evt-3","run_id":"run-8","seq":3,"project_id":"demo","group_id":"memory","revision":1,"step_id":"step-1","attempt_id":"try-1","execution":"mock","actor":"tool","type":"tool_blocked","at":"2026-12-14T01:00:00Z","payload":{"code":"MISSING_ASSET","route":"asset"}}
~~~

step_id、attempt_id 可空。actor 取 user / system / agent / tool。至少支持 run_created、tool_started、tool_succeeded、tool_blocked、tool_failed、asset_confirmed、revision_created、preview_ready、preview_selected、plan_approved、feedback_recorded、run_blocked、run_cancelled、export_verified。revision_created 记录父版本、变更前后引用、动作 ID 和原因。export_verified 记录 scope=group 或 film、manifest_ref 和实际采用的版本集合。

~~~json
{"schema_version":"human_feedback.v1","feedback_id":"fb-1","revision":1,"artifact_id":"preview-1","action_ids":["a2"],"decision":"edit","instruction":"回弹减半","reason":"动作太抢眼","scope":"group"}
~~~

decision 取 edit / accept / reject，scope 取 action / group / project。M7 校验归属，按 feedback_id 去重，原话留本地。M9 关联最终版本与实际修改。反馈 accept 不等于 plan_approved 或 export_verified。

Memory.retrieve 输入 {project_id,group_id,revision,query,limit}，返回 {items: MemoryRecord[]}。MemoryRecord 为 {schema_version:"memory_record.v1",memory_id,scope,project_id?,status,condition,suggestion,exceptions[],evidence_event_ids[],version}。scope 取 project / global，status 取 candidate / confirmed / revoked。仅返回适用且已确认、来源有效的记忆。检索失败记录降级并返回空列表，不阻塞预览。当前明确指令和锁优先。

M10 消费 M9 核验的真实采用数据，按独立项目计证据。mock、仅曝光、重试、未选预览均不算采纳。组导出可存项目案例，不推断全片采用。长期偏好须用户确认，撤销后立即停止召回。M7 不自行晋升记忆。

## 6. 交付与验收

1. 先交独立 runtime 模型、状态机、SQLite 检查点、mock 端口、M8 路由工厂、M9 outbox、M10 空召回。其次接真实可用的 M5/M6 端口。不要等待其他会话完成。
2. 测试同一命令重复提交只调用一次、同 ID 不同内容被拒、旧版本返回 409、v3 迟到不覆盖 v4、取消与重启、未知副作用不盲重试。
3. 测试五类分流、预算暂停、缺素材确认后新版本、无审批禁止导出、mock 不可正式导出、坏视频和错误回执不得成功、M9 断线补投、M10 不可用仍能预览。
4. 用 docs/m6_example.json 做 30 fps 回归，8 秒共 240 帧，组内第 186 帧开始聚焦。未具备真实能力时明确区分协议测试、模拟流程和真实渲染结果。
5. 在 docs/M7_IMPLEMENTATION.md 记录离线演示命令、测试结果、实际接口、模拟边界、未接能力和给 M8/M9/M10 的接入示例。交付可复现命令，禁止用模拟成功宣称真实成片已完成。
