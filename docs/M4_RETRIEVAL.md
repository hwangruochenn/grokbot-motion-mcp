# M4 召回、融合与两种 Qwen 重排

从仓库根目录执行。M4 是独立 Python 接口与 CLI。依赖 M3.1 的 SQLite 索引，索引准备见 [M3 检索说明](M3_CARD_SEARCH.md)。对比期间关闭个性化策略，所有方法共享同一份候选快照。

## 先用已有的 14 张人工标注跑通

PowerShell 示例使用独立试验库，首次建索引和新查询会调用配置的 Embedding API。compare 会向两个模型发送口播、意图与候选动作。每次用新的输出文件名保存实验。

~~~powershell
$python = '.\.venv\Scripts\python.exe'
$trial = 'data/card_retrieval_trial.db'
& $python -m perihelion.card_retrieval --index-path $trial index-reviews --reviews data/m2-annotations/card-text-annotations.json
& $python -m perihelion.m4 --index-path $trial --query docs/m4_example.json --method baseline --output data/m4-frozen.json
& $python -m perihelion.m4 --replay data/m4-frozen.json --method compare --output data/m4-compare.json
~~~

正式索引可省略 --index-path。--query 接受单对象或数组。已有 M2.4 的项目可把 --query 及路径替换为 --project 项目目录，读取当前版本全部段落。缺少 retrieval_hints 时需先完成 M2.4。--replay 直接读取先前报告中的快照，可脱离索引单独运行 baseline、qwen3-rerank、qwen-plus 或 compare。

qwen3-rerank 使用现有 rerank_pilot 的 DashScope 原生接口，复用 embed_base_url 的服务域名与 embed_api_key。qwen-plus 使用 IntentModel 的配置和结构化输出。不同服务域名需要独立配置 intent_api_key。

## 默认策略与实验变量

- 每路整卡取 20，每个局部提示取 10。原始名次从 1 开始，整卡按 UID 合并，每路贡献 weight / (rrf_k + rank)，未命中贡献为零。默认等权，rrf_k 为 60。
- 召回后排除禁用前缀。整卡按 max_materials 检查素材条目数。时长相差超过两倍时按比例降权。局部按原片段长度检查过长风险，素材未知标为 null，需在 M5 核实。
- 同源同区间合并并保留全部目标 beat_ids。不同局部查询轮流取候选。默认 10 个名额预留 3 个局部，空位互补。基线每两张整卡后插入一个局部。partial_slots 设为 0 可做纯整卡实验。局部命中不给父卡累计 RRF。
- 用 --options 文件路径传入 JSON，例如 {"rrf_k":10,"semantic_weight":0.4,"structure_weight":0.6,"pool_size":10,"partial_slots":3}。用 --final-k 调整推荐数，默认 3。
- 两种模型看到相同的查询和文档，输入不含 RRF、召回分数或人工答案。整卡携带命中渠道的描述和原动作，局部只携带对应区间的动作。qwen-plus 需返回完整排列、可用性、理由和原动作索引。

## 对比与下游读取

报告中每个 cases 元素含 snapshot 和 results。snapshot.rankings 是原始三路结果，candidates 保存 ID、来源版本、动作区间、原始名次、时长因子和模型实际看到的文档。excluded 记录排除原因。ID 只在当前段的快照内有效。

results 中 order 是完整排列，top 是最终可用推荐。qwen-plus 可以全部拒绝。比较纯排序时固定取 order 的前三个，比较最终可用率时单独看 top。人工按卡片和动作区间标注，分别统计整卡与局部命中。elapsed_ms 为重排阶段耗时，usage 记录通用模型返回的用量。没有人工标签时无法计算准确率。

状态 empty 表示没有候选。fallback 表示请求或输出校验失败，保留基线并以退出码 2 提醒。统计排名质量时使用两种模型都 ok 的相同查询，单独报告失败率。

~~~python
from perihelion.card_retrieval import open_retriever
from perihelion.m4 import Query, prepare, compare

snapshot = prepare(Query.from_segment(segment), open_retriever())
by_id = {c.id: c for c in snapshot.candidates}
for result in compare(snapshot):
    print(result.method, result.status)
    for key in result.top:
        candidate = by_id[key]
        print(candidate.card_uid, candidate.mode, candidate.action_indices)
~~~

M5 读取候选时用 card_uid 和 content_hash 回查，按 query_beat_ids 关联当前口播；通用模型建议的更小范围见 decisions。前置画面状态、素材缺口和真实触发时间需在规划阶段确认。
