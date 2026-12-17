# M3.1 整卡与局部检索

从项目根目录运行。索引和查询共用 Settings 里的 Embedding 模型、维度和磁盘缓存。
缺失的向量会请求配置的 API。原库以只读方式连接，检索时按卡片 UID 和内容哈希匹配当前版本。

## 用已有的 M2 标注试跑

以下命令使用独立的试验库。语义取原卡 intent，结构取人工标注的动作序列，局部取
reusable_intervals。导入时将旧 action_numbers 减一。这个试验用于验证检索流程，
正式改写质量需要用 M3.1 的检索描述单独评测。

~~~powershell
$python = '.\.venv\Scripts\python.exe'
$trial = 'data/card_retrieval_trial.db'
& $python -m perihelion.card_retrieval --index-path $trial index-reviews --reviews data/m2-annotations/card-text-annotations.json
& $python -m perihelion.card_retrieval --index-path $trial search --channel beat --query '放大局部并保留此前高亮内容' --top-k 5
~~~

单路查询的 channel 可选 semantic、structure、beat。批量查询使用
`search-hints --hints hints.json --top-k 20 --beat-top-k 10`，文件内容为 M2.4 的 retrieval_hints 对象。

## 导入已改写的卡片

默认索引在原库同目录的 card_retrieval.db。输入 UTF-8 JSONL，每行一张卡。
下面用占位符表示原库 cards 表中的 card_uid 和 content_hash。

~~~json
{"card_uid":"<uid>","content_hash":"<hash>","semantic_text":"比较多个方案后重点解释其中一项","structure_text":"并列展示三项，再放大第二项","beat_texts":[{"action_indices":[3,4],"text":"突出第二项，保留另外两项作为参照"}]}
~~~

~~~powershell
& .\.venv\Scripts\python.exe -m perihelion.card_retrieval index --profiles profiles.jsonl --profile-version qwen-plus:prompt-v1
~~~

版本名应标识改写模型和 Prompt 修订。更换版本、Embedding 模型或维度时用
`--index-path` 指向新文件。未知库格式会报错。单卡向量全部成功后才写入，
重跑同一卡会原子替换其全部局部阶段。原卡变更后旧索引项自动退出检索，需要重新导入对应卡。

action_indices 从 0 开始，组内连续，组间有序且不重叠。允许跳过过渡动作和空数组。
局部 ID 按顺序生成 L1、L2 等。原片区间采用左闭右开，结束点取最后一个动作之后
首个更晚的动作起点，末段取原卡结束时间。该区间供预览定位使用。

## 在 M4 读取 M2.4 查询

~~~python
from perihelion.card_retrieval import open_retriever

retriever = open_retriever()
for segment in run.segments:
    if segment.retrieval_hints is None:
        continue
    result = retriever.search_hints(segment.retrieval_hints)
    for group in result.beats:
        for hit in group.hits:
            card = retriever.get_card(hit.card_uid, hit.content_hash)
            actions = [card.actions[i] for i in hit.action_indices]
            print(group.query_beat_ids, hit.beat_id, hit.score, actions)
~~~

run 是 M2 的 IntentRun。result.semantic 和 result.structure 各自按余弦相似度降序排列，
result.beats 为每条局部提示保留自己的排名。需要单路调用时使用 search_semantic、
search_structure 或 search_beats。融合、去重与重排由 M4 处理。
