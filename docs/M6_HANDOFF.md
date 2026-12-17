# M6 交接｜把已确认的动作计划变成可播放画面

2026-12-13 · 工作区 `E:\aphelion\perihelion` · Python `.venv\Scripts\python.exe`

## 先跑一条不依赖模型的样片

从 [m6_example.json](m6_example.json) 开始。它是人工构造的接口样例，时间已手工标定，不是录音测量值。即使 M5 还没写完、没有检索索引，也能从这个文件独立开发。第一条样片请让三张中文文字卡在画面上部依次滑入，轻微回弹。念到第二次“记忆”时，第二张放大，其余两张变暗并留在原位。把最后一个动作删掉并更新出口，再渲染一版同级总览。两版都要能单独回看。

先看 [Roadmap V3](CREATOR_AGENT_ROADMAP_V3.md) §1.4、M5–M8、P03/P04，[M5 设计背景](M5_HANDOFF.md)，以及 `projects/workflow.py` 中的 ProjectStore、Visual、Project 和 `projects/assets.py` 的 Asset。先执行 git status 和 git log 确认工作区。M3/M4 已发布在 feature/m3-m4，当前共享工作区可能仍是 feature/m2-4 并有未跟踪代码，别切换、清理或覆盖。M6 建议独立写在 `src/perihelion/render/`、`tests/test_render*.py` 和 `docs/M6_*.md`，先提供可独立运行的 CLI。M5 正在写 motion/、Studio 的 motion 页面及测试，M6 暂时不需要修改这些文件。若在单独工作树开发，请同步这两个接口文件。

## 用户确认的流程和分工

M5 按连续画面提供三份分镜，通常分别强调原卡迁移、跨卡组合、自由创作。人可以按口播阶段混搭、用自然语言修改。选完才细化、校验并批准一个版本。M6 接收该版本的**渲染视图**，无需选择参考、重新理解口播、调用模型或访问卡库。一个连续画面组可以跨多个 M2 语义段，只创建一次对象。引用原片仅供审阅，不可把原片直接当新成片。来源、修改记录、素材缺口与经验留在 M5。

## motion.v1 渲染视图

以 [完整 JSON 样例](m6_example.json) 为准。M5 将提供此格式的文件导出。建议命令形态为 `python -m perihelion.render --plan <json> --output <新目录>`，最终以 M6 实现为准。

| 字段 | 含义 |
|---|---|
| schema_version | 固定 motion.v1。版本不支持时明确报错 |
| project_id / source_revision / intent_run_id | M1 项目及版本、M2 运行。演示数据可用 0，真实项目要核对来源 |
| group_id / revision | 本次连续画面与方案版本。输出关联这两个值及项目，不覆盖旧版 |
| status / issues | 正式入口只接收 approved 且 issues 为空的版本。缺时间、缺素材、未知动作、冲突均不能静默跳过 |
| start_ms / end_ms | 全片绝对毫秒，左闭右开。组长等于 end_ms 减 start_ms |
| base_kind / locks | 底片类型与保护项。真实底片和音轨由 ProjectStore(root).load(source_revision) 读取，对照 visuals 的 timeline、source、asset、locked。演示 background 可由 M6 生成纯色底 |
| safe_rect | 左、上、宽、高，均为相对画布的比例，左上原点。只约束动效层。它是分配的区域，不能证明已避开人脸。安全区未知或放大后越界时提示重排 |
| entities | 稳定 ID 到显示文字的映射。绘制顺序以 visible 或 stagger_slide.targets 为准，不从字典猜位置 |
| entry_state / exit_state | visible 为有序对象 ID 数组，focus 为 ID 或 null。首版承接同级总览。聚焦态需要上一组的末帧布局和参数，无法复原时显式拒绝。出口是核对结果，不要用出口覆盖动画 |
| actions | action_id、op、targets、组内 start_ms/end_ms、params。时间全部已解析，M6 不再吸附字幕。动作结束后保持终态直到被后续动作修改。空列表合法，保留入口、底片和字幕 |

每项都满足 `0 <= start_ms < end_ms <= 组长`。用同一全片毫秒到帧函数映射组边界及动作边界，再减去组起始帧。样例 a3 开始在全片 18200 ms，组内 6200 ms。若从组内跳播，仍要能复原此前所有动作的终态。

| op | 参数与语义 |
|---|---|
| stagger_slide | direction 为 right 或 left，表示运动方向。stagger_ms 为相邻起点差。单项时长为动作总时长减去 (数量−1) × stagger_ms，必须为正。所有对象依次进入并等大落位 |
| bounce | amplitude_ratio 为相对于卡片高度的峰值位移比例，范围 0–0.25。对已落位对象做衰减的纵向回弹，结束位移为 0。减半例如 0.06 → 0.03 |
| focus | targets 恰好一项且已经可见。scale 为目标相对正常卡片的最终缩放，范围 1–2。others 为 dim 或 keep。dim 只弱化其他对象，不删除。切换聚焦时复原先前对象 |

颜色、字体、阴影、曲线及 dim 的具体透明度是 M6 可调样式，记录样式版本。若新增 zoom、restore、highlight、汇聚等组件，先商定参数和前置条件，再扩展两端的能力声明。当前自由创意在 M5 作为待实现项保留，不靠运行任意代码绕过审阅。

## 实现顺序与验收

1. 定义纯函数按时间输出 RGBA 动效层和 ID 对应的边界框。优先 Python/Pillow，FFmpeg 合成。当前系统有 ffmpeg、ffprobe，项目虚拟环境初查没有 Pillow。可添加可选 render 依赖，检查中文字体覆盖，不把本机字体路径写死。
2. 用样例验证 0、1400、2600、2900、6200、6700、7999 ms，另抽连续帧检查错峰、回弹幅度和终点。用深浅两种背景检查透明边缘，测小画幅、长文字和缩放越界。拒绝错误版本、未批准、重复 ID、越界、未知 op、不可见目标和无效参数。
3. 先出静帧对照及低清 MP4，保存 manifest，至少写输入哈希、项目/组/版本、组件版本、分辨率、帧率、帧数、产物路径、警告与失败原因。用 ffprobe 复查，帧数误差不超过一帧。没有真实音轨时注明静音样片。
4. 接入真实 M1 项目时按底片、动效、字幕顺序合成，保留口播主音轨。不要将参考片声音混入。无对应项目或素材时允许明确标识的占位预览，正式合成应失败并列出缺项。
5. 与 M5 联调两次导出，先用三模块聚焦，再用无聚焦版本。比较目标对象、触发帧、出口、回弹减半与锁定底片。报告方案错误和渲染错误各自的证据。不要写入反馈学习、正式卡库或提交媒体和密钥。
