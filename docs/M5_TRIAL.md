# M5 三案预览与回放

在仓库根目录使用 Python 3.12 项目虚拟环境、Pillow、系统中文字体和 PATH 下的 FFmpeg。当前本机使用现有 M6 依赖副本 Pillow 13.0.0。新环境需要安装 Pillow。目录研究版额外用 Arial Bold。输出目录须为新路径。

## 第一轮

~~~powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m perihelion.motion --out demo_outputs/run-a
& $py -m perihelion.motion --pilot E:/workspace/perihelion-embedding-pilot --out demo_outputs/run-b
& $py -m pytest -q tests/test_motion_planner.py
~~~

打开输出的 index.html，同步播放同一口播的三案，展开分镜核对原动作。选择记录下载为 JSON，数字 1 到 3 对应 A 到 C。页面只在本地保存下载结果，不自动批准或写入反馈库。每个场景目录有 context.json、三组分镜、动作、源索引、motion.v1 草案、帧检查点和 MP4。

固定案例 memory、tools、overview 使用本机卡库、人工字幕时钟和静音底片。A 的深色编号卡、横向居中展开和紫色聚焦在 M5 预览层按 step_directory 抽帧手工调整，通用 M6 仍为 jade-01。B 反向轻弹，C 同步入场。三案外观也有变化，不能单独归因于节奏。checklist 和 merge 记录为能力缺口，离线拒绝渲染。

旧评测回放读取 100 卡实验的单路 Top 3、三段旧文案，按 UID 回查当前动作。实体、锚点、焦点由人工指定，规则匹配并排与强调动作。q10 第三张卡缺失或变更，未补位。此模式只评估动作执行，不能评估 M4 或模型语义识别。

## 接入真实项目

~~~powershell
& $py -m perihelion.motion --project E:/workspace/my-project --report data/m4-frozen.json --method baseline --segment 1 --anchors anchors.json --online --out demo_outputs/run-c
~~~

示例路径需要替换为现有项目和匹配的冻结报告。项目需确认音频、字幕与单个连续底片。阶段内只按字幕首对齐时可省略 anchors。多个阶段共用一句时提供以 M2 beat ID 为键、全片绝对毫秒为值的 JSON，例如 `{"B1":13400,"B2":18200}`。M6 的动作起止为组内毫秒。项目入口一次处理一个段落，提供相邻口播，尚无跨组重排或自动焦点继承。

--online 使用现有 IntentModel 和配置，向选定模型发送口播、意图、候选动作、素材说明和修正草案，不上传媒体。每段分镜与动作各一次，校验失败每阶段最多再试两次，可能产生费用。HTTP 失败不会替换为离线结果。网络可用后可先用下列命令验证单组。

~~~powershell
& $py -m perihelion.motion --case memory --online --out demo_outputs/qwen-first
~~~

## 人工选定后导出

~~~powershell
& $py -m perihelion.motion --approve demo_outputs/run-a/memory --choice 2 --out demo_outputs/approved-b.json
& $py -m perihelion.render --help
~~~

导出按当前卡库复核来源和动作，重新编译并比对计划。M6 只接受批准后的计划。预览使用内存校验副本，磁盘计划始终保留 proposed 直到显式批准导出。标准 motion.v1 无专用皮肤字段，需保留研究版外观时使用原预览 MP4。

当前只验证三种原语及规则样片。Qwen 真实请求遇到 DNS 故障。未接入昨晚独立 ZIP 的版本工作台，未完成新 M4 报告与真实音视频全链路验证。

