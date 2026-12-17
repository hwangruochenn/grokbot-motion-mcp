# M6.1 编号卡样式

M5 生成的单案文件包含 board（分镜与借用证据）、creative（动作意图）及 plan（motion.v1）。组边界为全片毫秒，动作边界为组内毫秒。预览保留 proposed。显式批准后只导出 plan，正式渲染要求 approved 且 issues 为空。style.v1 为独立可替换的样式。原片 SHA-256 和采样位置随样式保存，动作时间、目标、顺序和焦点仍由计划决定。

## 重放已有 M5 方案

从项目根目录运行，输出路径应为新目录。重放不请求模型，不改变原案，也不会自动批准。

~~~powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m perihelion.motion --restyle demo_outputs/qwen-second/memory --style docs/step_directory.style.json --out demo_outputs/m61-replay
~~~

新生成 M5 预览可直接传 --style。M1 项目回放须附 --project 指向原项目。确认选案后，正式 M6 使用同一份样式文件。下面使用仓库自带的已批准样例。

~~~powershell
& $py -m perihelion.render --plan docs/m6_example.json --style docs/step_directory.style.json --size 960 540 --fps 30 --output demo_outputs/m61-formal
~~~

## 采样其他原片

~~~powershell
$clip = (Get-ChildItem -Path .\自媒体动效库 -Recurse -Filter step_directory.mp4 | Select-Object -First 1).FullName
& $py -m perihelion.render.extract_style --clip $clip --sample-ms 2250 --focus-ms 5150 --out demo_outputs/new-style.json
~~~

两个时间均相对原卡剪辑。选取稳定横排和单项聚焦时刻。第一帧至少两张相互分离、纯色、尺寸一致、上方大编号下方标题的卡片。检测按 1280 像素宽归一化，sample_boxes 坐标为左上右下。可省略聚焦帧，此时聚焦沿用普通编号颜色。检查提取出的卡数、颜色和比例后复用。不是通用版式分析器。

step_directory 的 7 张卡来自本机 FredTalk:a66de489:step_directory。采样和样式来源为人工指定，qwen-second 两案分镜未引用原卡。数字采用几何笔画，中文采用 M6 已安装字体。失焦模糊强度是可调近似值。为避免放大重叠，实际间距受最大缩放量约束。没有复用原片背景、文字或音频。

样片 A 在组内 6200 ms 放大记忆，B 在 6200 ms 回弹、6800 ms 放大。两案都是固定候选、人工锚点、合成底片和静音预览。C 原计划聚焦时间量化后不足一帧，未生成。

