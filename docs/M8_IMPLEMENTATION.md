# M8 分镜审阅与整片交付

在仓库根目录执行 `.venv\Scripts\python.exe -m perihelion.runtime.studio`，打开 http://127.0.0.1:8797/ 。保持单进程。使用已有启动脚本也可以。旧实例需重启才能加载新路由。

## 体验路径

本地规则模式输入两行“感知、规划、记忆。”和“检索、排序、生成。”，确认估时，自动生成。点击“分镜审阅与交付”，选择第一段，修改聚焦序号，保存生成。可播放上一版，锁定后继续下一段。半自动在选卡完成后即可进入审阅，按段生成。进入审阅后由 M8 接管该任务，旧写接口返回 409，历史项目自动跳转。复制文案会新建项目，需重新选择媒体。

无录音时先勾选明确无声。导出交接包只在本机生成 ZIP。本地自动合成不请求模型。交给合成 Agent 复用 IntentModel，授权后仅发送时间、轨道、种类、锁定、字幕标记和技术校验数值。一个 Director 调用两次结构化决策，先准许合成，再复核报告。未配置时只能打包。模型不能输入命令、路径或改稿。未接入常驻聊天任务。

## 调用约定

- 保留 /jobs、/demo。POST /m8/{job_id}/import/voice?ext=wav 或 /import/asset?ext=png 接收原始字节，单文件上限 512 MiB，仅任务开始前可写。所有写请求带 X-Studio: creator。
- GET /m8/{job_id} 获取 version。POST 同路径提交 {"version":7,"op":"open"} 初始化，之后可用 {"version":8,"op":"lock","index":0}。修改、重试、拆并、撤销、锁定均由 review8.Command 校验。索引从零开始，每次取最新 version。冲突返回 409，刷新只查询。运行中禁止并发写。
- 全部锁定后提交 {"op":"local","version":12,"silent":true}。联网模式用 agent 和 authorize_model，必须与服务端当前模型名匹配。轮询 running，读取 delivery.result。提交 {"op":"commit","version":14,"digest":"清单的 request_sha256"} 后方可 GET /m8/{job_id}/media/download。revoke 同样需要摘要。示例版本号仅作说明。
- assembly.py 中 Request、Segment、File 定义清单。artifact_id 直接使用相对路径。输出沿用 960×540，30 fps。字幕为片内已烧录，SRT 另附。source_actions 根据所选 M5 board.shots.sources 的实际索引生成，actions 记录编译后的渲染操作。样例在 demo_outputs/m8-assembly。handoff.zip 含相对路径对应的源片和字幕。result.json 为技术核验回执，未代表用户正式采纳。
- M7 继续负责每段真实预览。整片用 Studio 后台任务和版本校验，转码超时最多重试一次，未接 M7 持久化整片队列。重启后未完成任务可手动重试。M9 可从 data/studio_jobs/{job_id}/job.json 的 outbox 按 event_id 去重采集 studio_event.v1。快照按 revision_id 保留，legacy_snapshot 不推断历史曝光。未直接写 M9/M10 数据库、Trace 或学习策略。未配置自动补发。

## 验证与边界

`.venv\Scripts\python.exe -m pytest tests/test_m8.py tests/test_creator_studio.py tests/test_runtime.py tests/test_runtime_flow.py tests/test_studio.py -q`

76 通过。需要 FFmpeg、FFprobe、本地卡库。两次修改、已锁片段不变、失败重试、重复请求、缺件、下载门禁、撤销、旧快照、SRT、音频上传和正弦测试音轨均离线验证。模拟模型仅验证 Director，未实调付费服务。两个 HTML 内联脚本已做语法检查。浏览器进程启动和会话连接失败，桌面和窄屏未完成视觉验收。

本地 SRT 只支持从零开始连续的 1–30 条，每条至少 1 秒。无 ASR。视频在现有成品段模式下提取主音轨并保留原片，图片作为交接附件。透明层叠加仅在工具层提供，未由工作台生成或实测。音画误差校验比较轨道时长，不证明语义对齐。原片依赖已有媒体索引。字体许可未知，不随包分发。自然语言的离线效果限于现有规则。
