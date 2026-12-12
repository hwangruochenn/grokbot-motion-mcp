# M2 分段与意图识别

确认 M1 音轨、字幕和底片后，从仓库根目录运行。

```powershell
$python = '.\.venv\Scripts\python.exe'
$project = 'E:\workspace\my-video'
& $python -m perihelion.projects --project $project analyze-intent
& $python -m perihelion.projects --project $project show-intent
```

默认模型为 `qwen-plus`。通过 `PERIHELION_INTENT_MODEL`、`PERIHELION_INTENT_BASE_URL` 和 `PERIHELION_INTENT_API_KEY` 配置支持 JSON Schema 的 Chat Completions 服务。意图模型和 Embedding 使用同一地址时可复用已有凭据。通过 `PERIHELION_INTENT_TIMEOUT_SEC` 设置单次 HTTP 调用超时。

## M2.1 至 M2.3

M2.1 用 Python 按阶段选择输入。M2.2 读取定稿字幕和锁定底片区间，返回全片 global_context（topic、summary、entities、groups）及连续段落的结束字幕 ID 和理由。摘要和有序集合供各段共享。底片锁按时间相交筛选。

M2.3 每段独立请求一次，携带全局信息、当前段、紧邻的前后各一段、切段理由及本段锁。默认最多 4 个并发请求，PERIHELION_INTENT_WORKERS 可设 1～16。程序按原文顺序保存结果。实体和集合直接引用全局 ID，局部可新增有字幕证据的对象。阶段使用类型、描述、relation_ids 和本段引文，next_focus 需要下一段证据。

修改 src/perihelion/prompts/segmentation_v1.md 或 intent_extraction_v1.md 末尾的反例区即可追加案例，下次分析读取新内容。attempts 记录模板摘要、输入引用、耗时、服务返回的用量、输出和错误。每次格式或业务校验失败后单独修复一次。切段失败保留全稿并标记降级，单段失败只降级该段。传输失败直接降级。按 segment_number 排查对应段。

人工边界文件可附带 global_context，省略时只提供相邻原文与局部信息。已有人工分段时，可以给 `analyze-intent --boundaries` 一个 JSON 文件。每个边界给出最后一个字幕 ID 和理由。

```json
{"boundaries":[{"end_id":"S002","reason":"完整介绍三个并列对象"},{"end_id":"S004","reason":"进入单项讲解"}]}
```

结果按 M1 修订号保存在项目数据库。每段的 `route_query` 可直接构造现有 Router 的查询，适用整卡召回。新结果用原文和 discourse_tag 构造查询，两个 hint 留给 M2.4，历史检索提示仍可读。换字幕或底片后，从新修订重新分析。

从结果复制一个段落的 `frame` 到 JSON 文件，修订后用 `revise-intent 1 .\frame.json` 保存为新分析版本。编号从 1 开始。程序保留原始模型尝试和父分析版本。

## 卡库改造样本

从仓库根目录用同一份卡库生成独立的 200 张卡样本。

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -m perihelion.projects.card_enrichment --db data/perihelion.db --count 200 `
  --reviews data/m2-annotations/card-text-annotations.json `
  --output E:\workspace\perihelion-m2-cards\perihelion-m2-cards-200.json
```

程序按来源视频轮流抽样，在每个视频内兼顾动作类型和时长。原卡 UID、原动作、触发词、时间戳和内容哈希随结果保留。动作抽象、对象关系、结束状态和候选区间均通过从 1 开始的原动作编号引用。单张卡改写时保留原内容哈希，原卡变更后重新核对证据。

`needs_review` 是从原动作描述提取的规则草稿。`card_text_annotated` 表示动作文字已逐项校核。复用区间的上限取后一动作的开始时间，最后一拍取卡片结束时间。实际可借区间需要看片确认。生成结果单独存放，在线排序读取现有卡库。
