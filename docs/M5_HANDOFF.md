# Perihelion M5 交接文档｜全片规划、局部改编与动作连接

交接日期 2026-12-12 · 工作目录 `E:\aphelion\perihelion` · Python `.venv\Scripts\python.exe`

## 1. 新会话从这里开始

> 请先读本文件和第 2 节列出的仓库代码，核对当前分支、未提交文件和 M4 的最新接口。你负责 M5。先用第 4 节的三个口播变体演示从候选到动作计划的过程，说明输入、输出、技术选择、必要性和最小实现方案。先讨论，等我确认后再写代码。请用中文解释 Agent 开发术语和工程取舍。保持简单，复用现有模型与项目存储。其他会话可能并行开发 M3、M4，请保留它们的工作，不切换分支，不自动提交或推送。

**M5 的交付物是一份可以审阅、校验、交给 M6 执行的动作计划。** M4 推荐哪些卡片和片段值得借用。M5 决定借哪几步、替换哪些对象、什么时候触发、与前后画面如何衔接。M6 将计划绑定到实际组件并渲染。用户可以拒绝所有推荐、手动指定来源或只保留底片和字幕。

## 2. 交接时的代码事实

当前分支 `feature/m2-4`，HEAD 为 `e50de243`。以下状态是本工作区快照。新会话先执行 `git status --short --branch` 和 `git log -1 --oneline`，再检查实际文件。若新会话只有 Git 提交，可能缺少这份文档和 M3.1 的未提交文件。

| 先读什么 | M5 需要使用的内容 |
|---|---|
| [Roadmap V3](CREATOR_AGENT_ROADMAP_V3.md) §1.4、M3–M6、M9–M10、P07 | 贯穿案例、两级规划、来源追踪、人工修改和验收边界 |
| [M1](M1_WORKFLOW.md)、[M2](M2_WORKFLOW.md)、[workflow.py](../src/perihelion/projects/workflow.py) | ProjectStore(root).load(revision) 读取项目，load_intent(source_revision) 返回运行 ID 和 IntentRun。项目库为 project.sqlite3 |
| [intent.py](../src/perihelion/projects/intent.py)、[alignment.py](../src/perihelion/projects/alignment.py) | IntentSegment.subtitles、frame、retrieval_hints、degraded。IntentFrame 中重点看 entities、groups、relations、progression、outcome、next_focus、visual_requirements。Evidence 只有 subtitle_id 和 quote |
| [M3.1 使用说明](M3_CARD_SEARCH.md)、[search.py](../src/perihelion/card_retrieval/search.py)、[命中结构](../src/perihelion/card_retrieval/schemas.py) | search_hints 返回 semantic、structure、beats 三组排名。借用前用 get_card(card_uid, content_hash) 回查版本和原始动作 |
| [schemas.py](../src/perihelion/schemas.py)、[verifier.py](../src/perihelion/verifier.py) | ChoreographyCard.actions 保存真实动作；旧 PlannedCard、PlannedBeat 和 SubBeatVerifier 可校验完整单卡。多来源拼接需要按实际执行动作检查冲突 |

M3.1 的三路检索在本地未提交。此前用模拟向量联调了 14 张旧标注卡和 19 个区间。交接时未找到正式 card_retrieval.db。M4 新版融合、去重与重排接口尚待确定，现有 router.py 是旧路径。正式检索效果尚未验证。

**并行开发办法** — 先用固定候选和手工核对的原卡快照跑通单段计划。为 M4 保留一个输入转换函数，等真实返回结构确定后替换。Roadmap 的 P07 完整验收依赖 P04 合成预览和 P06 检索接入，离线计划通过后仍需做实际联调。

## 3. 建议的最小接口，待确认

建议用一个局部规划函数 plan_segment(context, candidates) 返回 SegmentPlan。候选、时间锚点和锁由调用方显式传入，便于用同一份输入重放。以下名称为草案。

| 输入 | 内容 | 由谁提供 |
|---|---|---|
| 项目版本与时间 | project_id、source_revision、intent_run_id、目标段标识、起止毫秒、字幕、素材引用、底片类型 | M1、M2 |
| 目标表达 | 当前段原文、IntentFrame、下一句及其字幕证据、用户明确要求 | M2、用户 |
| 前后画面 | 上段出口中的可见对象、焦点、布局，当前段锁定项和可用组件 | 上段计划、项目配置、M6 |
| 候选列表 | 每项含 card_uid、content_hash、整卡或局部范围、命中摘要、关联目标节拍、可用的原始动作与素材要求 | M4 或固定样例 |

候选适配注意两点。M3.1 的 BeatMatches.query_beat_ids 指向新口播，BeatHit.beat_id 和 action_indices 指向原卡。CardHit 只有整卡证据。M4 的名次和分数用于挑选参考，不能用来推断动作时间或强制采纳。遇到 frame 缺失、降级输入或素材缺口时，保留已知事实并给出待确认项。

### 三套标识与两条时间轴

| 类型 | 示例 | 规则 |
|---|---|---|
| 新口播语义阶段 | B1、B2 | 引用 M2 progression，跨段引用需携带段标识 |
| 原卡局部阶段与动作 | L2、[3, 4] | 绑定 card_uid + content_hash。索引从 0 开始，旧 action_numbers 或 Roadmap 的 beats_1based 仅在转换时减 1 |
| 新计划动作 | a1、a2、a3 | 同一计划谱系中稳定，用于依赖、审阅、补丁与回滚 |
| 原片时间 | source_sec、clip_sec | 单位秒，分别相对原片和原卡。供定位与参考节奏使用 |
| 新片时间 | start_ms、end_ms、local_ms | 项目时间用毫秒。段内毫秒等于项目锚点毫秒减段起点毫秒。执行区间按左闭右开处理 |

### M5 输出给 M6 和审阅者的内容

- **计划版本**保存输入版本、父计划版本、状态和锁。建议状态包括 proposed、needs_review、approved。只有已通过校验且按项目要求获批的版本进入正式执行。
- **来源与改编**逐项记录原卡版本、原动作索引和区间、借用角色、目标动作 ID、实体替换、保留与舍弃内容及原因。单独借用风格时标为 style。允许一个计划引用多张卡。
- **执行动作**记录 action_id、op、targets、anchor 或 after、局部起止毫秒、参数、素材引用、读取条件、写入属性、结束状态。可选回弹依赖滑入完成，口播聚焦绑定语义证据。
- **出口与审阅**保存 exit_state、缺少的素材、未决锚点、冲突和受影响的后续动作。允许动作列表为空，并注明保留底片与字幕的原因。

## 4. 首个验收案例

口播第一句为“一个 Agent 有三个模块，规划、记忆和工具调用。” 真人出镜，底部留字幕，卡片避开脸。参考片段提供同级对象依次出现的逻辑。所有测试使用相同的第一句与候选，只替换下一句。

| 下一句 | 应有动作 | 出口状态 |
|---|---|---|
| 下面先讲记忆。 | a1 三项依次滑入，a2 可选轻微回弹，a3 在第二次提到“记忆”时聚焦 e2 | 焦点 e2，其他对象按明确要求保留或弱化 |
| 这一期先介绍到这里。 | 保留三项总览，省略 a3 | 三项同级可见，无焦点 |
| 下面先讲工具调用。 | 沿用 a1 和 a2，更新 a3 的目标及对应字幕锚点 | 焦点 e3 |

**重复词定位** — 先查 next_focus.evidence 的 subtitle_id 和 quote，再找对齐证据。字幕只给句级时间时，不凭空填写词级时间。若同一字幕中有多次命中，使用明确位置或人工锚点消歧。若聚焦触发位于下一段，当前段出口保留三项，由下一段承接聚焦，避免越界或重复执行。

下例仅展示 a3 的意图草案。示例 ID 来自测试场景，实际执行前由程序解析证据并补齐时间、来源和参数。

```json
{
  "action_id": "a3",
  "op": "focus",
  "targets": ["e2"],
  "anchor": {"subtitle_id": "s2", "quote": "记忆"},
  "requires_visible": ["e2"],
  "writes": ["e2.scale", "e1.opacity", "e3.opacity"],
  "params": {"others": "dim"}
}
```

## 5. 最小实现顺序与验收

1. **单段手工计划**。用 Pydantic 定义输入和输出，准备三种口播变体、固定候选和已知时间。先验证目标实体、来源和锚点能对应，再引入模型。建议代码放 src/perihelion/motion/，测试放 tests/test_motion_planner.py。
2. **程序校验**。依次模拟动作状态。检查来源版本、索引、素材、目标可见性、依赖顺序与环、时间越界和属性冲突。不同对象或属性可并行，同一对象同一属性并发写入须有明确组合规则。若滑入未完成就要聚焦，先缩短错峰，再去掉可选回弹，仍冲突则交给用户审阅。
3. **局部模型规划**。模型从给定候选中挑选动作、提出对象映射和改编理由，输出结构化草案。Python 负责事实回查、时间计算和校验。校验失败时返回具体动作与原因，限制修正次数，保留失败记录。
4. **全片衔接与局部修订**。全片只传章节目标、底片、锁定转场、已用动作和对象依赖摘要。局部规划读取当前段、前段出口、下一句、相关素材及已确认经验。按 action_id 提补丁，查看影响范围后另存版本。已批准段落或锁定项冲突时保留原版。
5. **联调**。同一段录音和底片分别使用人工方案、固定卡、自动选卡，比较来源、动作、触发位置、预览与最终采纳。M9 记录输入、补丁与导出版本，M10 只使用经过确认的长期经验。预览、放弃和缺素材不直接更新整卡 Bandit。

补充回归场景按 Roadmap 覆盖以下情况。

- 选题、拍摄、后期三步进入选题时，保留步骤顺序。
- 六款工具只点名 Cursor 时，其他名称和素材标为待补。
- 编程三阶段按编号递进，禁止自动添加胜者。
- 四个工具由一个新增 Agent 承接时，区分新增主体和选中旧对象。若用户只要求缩回总览，允许停在总览。跨卡拼接前检查窗口、图标与汇聚目的地是否存在。
- 原卡已更新、候选为空、锚点不唯一、用户锁定动作被修改时，分别验证回查失败、保留底片、待确认和拒绝冲突补丁。

首轮讨论应确定三个决定：M4 最少交付哪些候选证据，跨段聚焦动作归属哪一段，M6 首批支持哪些操作和参数。优先给出一份能手工检查的计划和一份错误示例。确认后再实现，使用临时项目库和模拟模型运行测试。
