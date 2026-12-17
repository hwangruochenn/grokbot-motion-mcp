# M5 → M6 交接｜人工导演、动作计划与渲染边界

2026-12-13 · Perihelion · 工作目录 `E:\aphelion\perihelion`

**给接手 M6 的开发者**　先读本文件，再看 [M6 原交接](M6_HANDOFF.md)、[M5 实验](M5_TRIAL.md)、[编号卡样式](M6_1_STYLE.md)。旧文档中尚待实现的三种基础动作和编号卡换肤已可运行。本文区分现行接口与拟议升级，不要求先改 M5。

## 1. 当前创作方式与已确定的分工

用户看过 Astra 的 11 段口播、33 个候选，23 个评为整套可用，5 个只能借局部，5 个不适用。检索能启发创作，能否自主改编尚未得到验证。当前优先让用户导演。六组跨题材样片的外观和运动已获认可，可作为视觉验收参考。

| 角色 | 责任 |
|---|---|
| 用户 | 看原片、选卡、指定片段和改编意图，确认素材，挑选预览或要求局部修改 |
| M4 | 提供排序、原卡版本、命中阶段和动作索引。排名不构成采用决定 |
| M5 | 将 M2 语义、字幕锚点、选择和指令编成可验证的动作计划，保留来源与改编理由，处理修改、审批 |
| GrokBot / 素材检索 | 按用户选择 **B**，AI 主动寻找素材，展示候选供用户确认，确认后才使用。不得默认改成仅由用户上传或自动采用首个搜索结果 |
| M6.1 | 从参考画面提取可复用的样式。可显式指定与动作来源不同的样式 |
| M6 | 读取确定的计划、样式和素材，计算布局、插值、逐帧绘制、合成、输出诊断。渲染阶段不再推断创作意图或自行搜索下载 |

另两个已确认的 **C** 决策：

- **组件缺失**　复用已注册组件 → 用基础动作组合 → 仍不能实现时，由代码 Agent 独立开发新组件，经隔离测试和审核才注册。计划只引用已知操作，渲染器不执行任意生成代码。无法实现的效果显式报缺，交还 M5 和用户裁决。
- **指挥范围**　全片、语义段、参考卡、单个动作均可下指令。支持粗略指示、结构编排和精确时序，默认以结构编排为主。建议局部明确要求优先于全局偏好，锁定项、底片和字幕保护冲突时报告，不能静默覆盖。

产品目标是三份遵守同一指令的预览，分别偏还原、节奏优化和其他表现方式。用户可只借动作、只借样式或组合多卡。自由截取、区间循环、动作吸附、跨卡编排、全局指挥、素材确认和局部锁定是产品方向，当前 CLI 尚未提供完整交互。

## 2. 今天 M6 能直接收到什么

**正式入口为一份独立的、已批准的 motion.v1 JSON。** 可另传 `--style` 指向 style.v1 文件，真实项目还需 `--project` 指向 M1 项目目录。当前每次渲染一组、一个连续底片。不要把整个 M5 工作文件交给 Plan。

| 文件 | 内容和处理 |
|---|---|
| [context.json](../demo_outputs/qwen-second/memory/context.json) | M5 上下文，含实体、字幕、阶段、参考卡原始动作、哈希。用于审核和回查 |
| [2.json](../demo_outputs/qwen-second/memory/2.json) | 真实 Qwen B 案。board 是分镜，creative 是动作草案，plan 是 proposed 计划，preview_style 是预览标记 |
| [m6_example.json](m6_example.json) | 可直接传给 M6 的 approved 人工样例，和 Qwen B 案的时序不同 |
| [step_directory.style.json](step_directory.style.json) | 可选样式，含原片哈希、取样时间、检测框、颜色与排版参数。另行传递，不嵌进 v1 |
| M1 项目目录 | 根据项目版本、意图运行 ID 和音频哈希核对录音、字幕及已确认底片。不得使用底片自带音频 |

M5 的 `--approve` 会回查原卡版本、重新编译并比对计划，只导出批准后的 plan。不要手改状态绕过审核。预览阶段用内存副本做布局验证，不代表用户批准。样式文件目前需额外保存和传入，正式交付建议同时记录样式哈希，避免预览与导出用错版本。

### 可直接运行的完整 v1 样例

~~~json
{
  "schema_version": "motion.v1",
  "project_id": "demo",
  "source_revision": 0,
  "intent_run_id": 0,
  "group_id": "memory",
  "revision": 1,
  "status": "approved",
  "issues": [],
  "start_ms": 12000,
  "end_ms": 20000,
  "base_kind": "background",
  "locks": ["base", "caption_zone"],
  "safe_rect": [0.08, 0.09, 0.84, 0.52],
  "entities": {"e1": "规划", "e2": "记忆", "e3": "工具调用"},
  "entry_state": {"visible": [], "focus": null},
  "actions": [
    {"action_id": "a1", "op": "stagger_slide", "targets": ["e1", "e2", "e3"], "start_ms": 1400, "end_ms": 2600, "params": {"direction": "right", "stagger_ms": 200}},
    {"action_id": "a2", "op": "bounce", "targets": ["e1", "e2", "e3"], "start_ms": 2600, "end_ms": 2900, "params": {"amplitude_ratio": 0.06}},
    {"action_id": "a3", "op": "focus", "targets": ["e2"], "start_ms": 6200, "end_ms": 6700, "params": {"scale": 1.25, "others": "dim"}}
  ],
  "exit_state": {"visible": ["e1", "e2", "e3"], "focus": "e2"}
}
~~~

### 字段与时间约定

- `project_id / source_revision / intent_run_id` 标识 M1、M2 来源，`group_id / revision` 标识这组动作及其版本。正式入口只接受 approved 且 issues 为空。模型严格拒绝未知字段。
- 顶层 start_ms、end_ms 是全片绝对毫秒，动作 start_ms、end_ms 是相对组起点的整数毫秒，区间左闭右开。示例里聚焦起点为 12000 + 6200 = 18200 ms。按绝对时间量化再减组首帧，不能把两个相对值分别四舍五入后相加。量化后至少一帧。
- `safe_rect` 是归一化 [左、上、宽、高]，当前底边还限制在画面高度的 78% 内。locks 是锁定标记，不代表已支持任意人脸遮挡检测。
- entities 是 ID 到文字的字典。targets 是 ID 数组。当前布局由 Scene 自动横排，不能直接传坐标、图片、嵌套对象或任意缓动参数。
- entry_state 与 exit_state 均包含有序 visible 和单一 focus。出口必须与实际动作结果一致。当前不支持带焦点入场、焦点恢复或跨组继承完整坐标。
- 原片截取区间是参考证据，按原卡 clip_sec 计秒；source_sec 是原始长视频时间。源动作索引从 0 开始。新口播的时间由目标锚点和动作依赖决定，不能照搬参考片段长度。

| op | params | 执行约束 |
|---|---|---|
| stagger_slide | direction 为 left / right，stagger_ms ≥ 0 | 只引入新对象。总时长包含错峰，单项时长为总时长减去 (对象数 − 1) × 错峰间隔 |
| bounce | amplitude_ratio 在 0 到 0.25 之间 | 目标必须落位。同一对象的回弹不能重叠 |
| focus | scale 在 1 到 2 之间，others 为 dim / keep | 单目标、已落位，M5 要求放大值大于 1。聚焦与聚焦不能重叠；即使参数合法也须检查安全区和碰撞 |

真实 B 案依次在组内 1400、2000、2600 ms 引入三个实体，6200–6800 ms 仅记忆回弹，6800–7100 ms 聚焦记忆。A 案 6200 ms 直接聚焦。C 案曾因聚焦不足一帧失败。两份通过的分镜都没有原卡引用，目录样式由人工指定，不能记成自动选卡成功。

## 3. 本机复现

先运行 `git status --short --branch`。共享工作区存在未跟踪模块，不要切分支、清理或覆盖。使用已有虚拟环境、Pillow、中文字体、FFmpeg 和 ffprobe。以下命令在仓库根目录运行，输出目录每次新建。无需模型或付费 API。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
$dest = Join-Path 'demo_outputs' ('m6-handoff-' + [guid]::NewGuid().ToString('N'))
& $py -m perihelion.render --plan docs/m6_example.json --style docs/step_directory.style.json --size 960 540 --fps 30 --output $dest
& $py -m pytest -q tests/test_render_style.py tests/test_motion_planner.py
~~~

查看 preview.mp4、manifest.json、rgba 透明帧和关键帧。上例应为 8 秒、240 帧、无声。去掉 --style 应能使用默认 jade-01。真实项目追加 --project；核验音轨、字幕、底片裁切和锁定。

已有草案换肤可使用下列命令，不会调用模型或改变原计划：

~~~powershell
& $py -m perihelion.motion --restyle demo_outputs/qwen-second/memory --style docs/step_directory.style.json --out ($dest + '-review')
~~~

## 4. 待协商的接口升级，以下不是现有字段

建议保留 v1 兼容路径。先与 M5 约定新版 schema、能力清单和回传错误，再扩充组件。当前 v1 不接受下列扩展，不能直接塞进 params。

| 需要协商的内容 | M5 / 素材侧交付 | M6 侧承接 |
|---|---|---|
| 参考与改编 | 每段来源 UID、版本、原片起止、动作索引、借用动作或样式、用户要求 | 保留可追溯关联，跨卡引用不能混淆；可另存审核文件 |
| 素材 | 用户确认的 asset_id、类型、项目内路径或 M1 引用、哈希、可用区间、来源及确认记录 | 验证文件、类型、范围与哈希。缺失时回传资产 ID，禁止擅自补图 |
| 视觉对象 | 文本、数字、Logo、图片、视频、图表、组及父子关系 | 统一坐标、锚点、层级、裁切、适配和安全区 |
| 高级动作 | 比较、汇聚、局部高亮等可展开组件，含子动作 ID 和覆盖参数 | 声明版本、参数范围、依赖、读写属性、最短时长和可用降级路径 |
| 修改和衔接 | 经合并的指令、稳定 action_id、锁定项、上一组出口 | 返回布局与可见状态、冲突动作、所需最小修改范围，支持复用未改部分 |

建议错误报告至少包含 group_id、action_id、错误码、实际值、建议值及能否局部修复。示例为 `SUBFRAME_ACTION`、`MISSING_ASSET`、`UNSUPPORTED_OP`。目前 M6 主要通过异常和 manifest 记录失败，尚无统一错误协议。

## 5. 优先验收案例

**第一条建议用 Astra 第 8 段、第 2 候选。** 用户原话为“最后的对比就足够了 21s开始的哪个”。仅该参考区间已明确。原卡 28 秒，21 秒处已有表格，22.53 秒压暗并出现左侧指标，25.53 秒出现右侧数据和 VS。截取开头要继承表格状态，不必重演前 21 秒。来源见 [Astra 评测页](../demo_outputs/astra-blind-01/Astra-Review.html)。

新稿是两项内部评估各自的前后变化。数学研究题 67.3% → 78.5%，KernelGen 1P 60.8% → 76.5%。保留最高推理强度等限定，不能误画成两个任务互相比输赢。可提案“第一组展示后上移，再出现第二组”，待用户确认。官方表格若缺失，交给 GrokBot 搜索并由用户确认。先用标明为示意的测试底片验收组件，不要把模拟数据图伪装成官方证据。

接下来参考 [六组对照视频](../demo_outputs/m61-six-v2/M61-six.mp4) 与 [studies.py](../src/perihelion/render/studies.py)。01 目录换焦、04 图标汇聚、05 四宫格原位放大归位、06 片段抽离替换、07 关键词高亮分支、08 横排选图与局部聚光。这些是手工样片，尚未全部注册为通用 op。组件验收需用另一段口播替换内容，检查渲染逻辑中没有写死台词、文件和时间。

## 6. 开发边界

修改优先放在 `src/perihelion/render/`、`tests/test_render*.py` 和独立说明。先读 `motion/schemas.py`、`motion/planner.py`、`motion/__main__.py`、`render/__init__.py`、`render/source.py`、`render/styles.py` 与 `render/__main__.py`。M5 代码本轮不改。接口提案先给出新旧样例、兼容测试与新增组件清单，避免 M6 单方面引入 M5 无法生成的正式字段。
