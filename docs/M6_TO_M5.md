# M6 → M5 并行开发契约

2026-12-13 · 对应 [最新导演流程](M6_FROM_M5.md)、[v1](M6_HANDOFF.md)、[编号样式](M6_1_STYLE.md)、[Roadmap V3](CREATOR_AGENT_ROADMAP_V3.md) M5–M8。

**M5 可以立即开工。** 保持现有 motion.v1 路径可用。下文冻结新增文件的第一版联调格式，供两边独立构造测试数据。新增格式尚未实现，未收到真实能力清单前只能模拟，不能显示“已支持”或允许正式导出。跨模块变更先更新契约和双方样例，破坏性变更升版本。

## 1 责任与交付顺序

近期优先按导演指定的原片区间重建可编辑组件。目标是动作与视觉风格高度相似，允许换文案、素材、数量、时序和运动参数。先验证单个参考片段的迁移，后续扩展跨卡组合。统计高频需求与按需补组件并行。

| 生产方 | 接收方 | 文件与职责 |
|---|---|---|
| M6 | M5、M7 | capabilities.json 发布已验证能力及可编辑范围 |
| M5 | M7 转交组件开发流程 | request.json 记录参考、导演指令、替换目标和缺口。可先于组件存在 |
| M5 | M6，未来经 M7 调度 | plan.json 为独立动作计划。可另附 style.json、真实 M1 项目根和已确认资产。禁止传整个会话作为计划 |
| M6 | M5、M7 | result.json 记录执行状态、问题、产物、实际出口和依赖版本 |
| M7 | 各工具与用户 | 保存任务、分派素材检索或组件开发、重试、等待人审、恢复和导出。M7 未接入时用文件手动传递 |

M5 保留自然语言、分镜、选卡证据、修改历史和审批。按全片、语义段、参考卡、动作逐层细化，局部明确要求优先，锁冲突交用户。局部修改保留未变 ID，产生新 revision，旧审批不继承。GrokBot 主动搜素材，用户确认后才可绑定。M6 不选卡、不搜素材、不吸附字幕、不改导演决定。

## 2 现有通路保持不变

[m6_example.json](m6_example.json) 是有效 motion.v1。现有 CLI 继续使用 --plan、可选 --style、真实项目 --project 和独立 --output。正式计划必须 approved 且 issues 为空，由 M5 原有批准流程导出。预览不回写批准。仅 stagger_slide、bounce、focus，实体为 ID 到文字，入口与出口为 visible、focus。custom 仅留在 M5 创意层。禁止向 v1 或其 params 塞新字段。style.v1 仅按现有样式族使用，样式与动作来源可不同。

## 3 尚无组件时先交 request.json

下例是**模拟输入**。仅 Astra 第八段第二候选从 21 秒借用已经确定。两组顺序、示意底片与时间均为测试提案。示例 UID、哈希、版本上线前必须换成真实值。

~~~json
{
  "schema_version":"component_request.v1",
  "request_id":"req-8-1","project_id":"demo","group_id":"astra-08","revision":1,
  "references":[{"card_uid":"fixture-card","version":"1","clip_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","in_ms":21000,"out_ms":28000,"borrow":["motion","style"],"entry_note":"表格已经可见"}],
  "instruction":"只借末段对比。两项分别比较前后数值，保留最高推理强度等限定。",
  "slots":{"background":null,"rows":[{"label":"数学研究题","before":"67.3%","after":"78.5%"},{"label":"KernelGen 1P","before":"60.8%","after":"76.5%"}]},
  "editable":["rows","background","duration_ms","direction"],
  "missing_assets":["background"]
}
~~~

字段均必填。references 为有序数组，borrow 为 motion、style 的非空子集。时间相对原卡剪辑，左闭右开，按 UID、版本、哈希解析授权参考。原长视频时间由来源映射另记。slots 为命名 JSON 数据，缺素材用 null 并列入 missing_assets。editable 为希望开放的参数名。M5 保留每条指令与引用的关联。参考画面仅供分析，不得直接用作新片底片。截取起点已有的画面必须重建或绑定经确认的替代素材。

M7 先查已注册能力，再尝试组合，仍不满足才安排代码 Agent。M6 提供接口、隔离测试和样片，人工验收后发布版本。生成代码不能通过计划传入。新能力上线后由 M5 根据清单重新绑定并预览，不自动批准。无法实现时明确回报缺口。

## 4 capabilities.json 与 motion.v2 最小闭环

新增能力清单 schema_version 为 capabilities.v1，registry_version 为不可变字符串，components 为数组。每项必含 op、version、implementation_sha256、params_schema（JSON Schema 2020-12，拒绝额外字段）、target_kinds、min_targets、max_targets、reads、writes、min_frames、asset_kinds、style_families、entry_requirements、exit_effects、example。范围与枚举写进 schema。reads、writes 是目标属性名数组，前后条件为可读字符串数组，例子为完整动作。仅列 verified 实现。M6 负责最终预检，组件缺失不得回落到最近版本。

首轮只约定一个用于联调的组合组件 compare_rows@1.0.0。下例为待实现的静音示意预览，禁止当成官方表格或已批准创意。一个组件管理内部排版与运动，M5 不必拆每一帧或提交坐标。

~~~json
{
  "schema_version":"motion.v2","project_id":"demo","source_revision":0,"intent_run_id":0,
  "group_id":"astra-08","revision":1,"status":"proposed","issues":[],
  "start_ms":12000,"end_ms":20000,"base_kind":"background",
  "locks":["base","caption_zone"],"safe_rect":[0.08,0.09,0.84,0.52],
  "request_ids":["req-8-1"],"registry_version":"fixture-1","style_sha256":null,
  "assets":[],
  "entities":{
    "table":{"kind":"text","text":"示意底片 · 非官方表格"},
    "math":{"kind":"metric","label":"数学研究题","before":"67.3%","after":"78.5%"},
    "kernel":{"kind":"metric","label":"KernelGen 1P","before":"60.8%","after":"76.5%"}
  },
  "entry_state":{"visible":["table"],"focus":null,"snapshot_sha256":null},
  "actions":[{"action_id":"a1","op":"compare_rows","version":"1.0.0","targets":["math","kernel"],"start_ms":1000,"end_ms":6500,"params":{"direction":"up","offsets_ms":[0,3000],"qualifier":"内部评估 · 最高推理强度"}}],
  "exit_state":{"visible":["table","math","kernel"],"focus":null}
}
~~~

契约规则如下。

- 顶层字段按上例全部必填，拒绝未知字段。沿用 v1 的来源、锁、时间和安全区语义。request_ids 仅追溯，渲染无需读取 request。style_sha256 为独立样式文件原始字节 SHA-256，null 表示采用固定组件版本的默认样式。审批绑定计划、样式、资产和组件版本，任何变化重新审阅。
- 实体为稳定 ID 到带 kind 的对象。首轮 text、metric 如例，image 为 kind 和 asset_id。背景表格正式使用时将 table 换成 image，保持实体 ID。素材项必含 asset_id、kind（首轮 image）、path（项目内相对路径）、sha256、source（来源字符串）、confirmation_id（用户确认记录）。M6 校验确认记录、类型、路径范围和内容，禁止联网取图。视频、嵌套组、遮罩等后续按能力协商，暂不发送。
- compare_rows 的 targets 为 1–4 个尚未显示的 metric，顺序即展示顺序。direction 首轮仅 up。offsets_ms 为相对于动作起点的整数数组，长度等于目标数，首项为 0，严格递增且小于动作时长。每个窗口至少一帧。下一项出现时已有项上移，保留每项内部的前后关系和非空 qualifier。只读已显示底图，不修改底片，写目标 position、opacity、visible。退出时按序追加全部目标，焦点不变。不同指标之间禁止画 VS。真实数据的限定语由 M5 按来源确认。
- 组时间为全片绝对毫秒，动作为组内毫秒，区间左闭右开。整数 fps 下 F(t)=floor((t×fps+500)/1000)，局部帧为 F(组起点+局部毫秒)−F(组起点)。所有边界含子动作统一换算。零帧、越界、同对象同属性并发写且无组合规则均报错。保持动作终态，按实际结果核对出口。
- snapshot_sha256 为上一组实际出口快照的内容哈希，null 仅用于可由实体和默认布局还原的入口。快照由调度方按哈希附带，含对象 ID、位置、尺寸、缩放、透明度、层级、焦点与画幅。缺失或不兼容时拒绝猜测。局部修改后仅在出口或依赖变化时使下游缓存失效。

## 5 M6 → M7 / M5 执行回执

调度参数独立于计划，含 run_id、attempt_id、mode（preflight / preview / export）、width、height、fps、输入文件和新输出目录。预检不绘制。预览允许 proposed 或 approved 且 issues 为空，正式仅 approved 且 issues 为空。needs_review 仅可预检。正式拒绝示意素材。以下为模拟失败回执。

~~~json
{
  "schema_version":"render_result.v1","run_id":"run-8","attempt_id":"try-1",
  "project_id":"demo","group_id":"astra-08","revision":1,"mode":"preview",
  "status":"blocked","artifacts":{},"actual_exit_state":null,"snapshot_sha256":null,
  "diagnostics":[{"code":"UNSUPPORTED_OP","action_id":"a1","asset_id":null,"actual":"compare_rows@1.0.0","expected":"verified component","local_fix":true,"hint":"查组合能力或提交 req-8-1","route":"component"}]
}
~~~

字段均必填。status 为 ok / blocked / failed。diagnostics 为数组，actual、expected 可用任意 JSON 值，无关联 ID 用 null。local_fix 表示可局部修复，不代表授权自动修改。artifacts 使用输出目录相对路径，预检成功仅需 manifest，渲染成功含 manifest、video、keyframes（路径数组）、snapshot。成功渲染填写实际 visible、focus 和快照哈希。manifest 记录输入与素材哈希、组件实现、样式、字体、后端版本、画幅、帧率、帧数、音轨和警告。v1 由后续适配器包装，当前 CLI 不承诺该回执。

| code | route | M7 下一步 |
|---|---|---|
| MISSING_ASSET / UNCONFIRMED_ASSET | asset | GrokBot 找候选，等用户确认 |
| UNSUPPORTED_OP / VERSION_MISMATCH | component | 查注册表、组合或新建组件任务 |
| SUBFRAME_ACTION / WRITE_CONFLICT / LAYOUT_OVERFLOW / STATE_MISMATCH | planner | 回 M5 提局部修改，保留锁与旧版 |
| LOCK_CONFLICT / APPROVAL_REQUIRED | review | 等用户决定 |
| RENDER_FAILED / OUTPUT_INVALID | renderer | 核查日志和产物，预算内重试，重复同错暂停 |

## 6 双方独立验收

1. M5 用上述 request、v2 示例和 blocked 回执做离线测试。无真实清单时仅展示模拟预览状态。M6 用同一示例测试预检与渲染。双方继续以 v1 样例 30 fps、240 帧、组内第 186 帧开始聚焦为回归基线。
2. M6 先交能力清单与成功、失败回执，再接实际后端。候选为 [OpenMotion](https://github.com/nexu-io/openmotion) 的参考片重建和 HTML 合成流程。后端项目文件不进入 M5。对比现有路径的中文排版、逐帧定位、透明层、音轨保留和重复导出一致性后再定选型。
3. 联调时换一套文案、换确认图片、把两项改成三项、修改第二项出现时间。检查无需改组件代码、未重演前 21 秒、未使用原片像素或声音、限定语可读、锁与字幕安全区不变。无官方素材只交示意预览。验收通过后再开放正式能力。
