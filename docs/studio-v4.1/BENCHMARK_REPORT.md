# Perihelion V4.2 离线基准

每项显示实测分子、有效分母、适用数及未知数。比率采用 0–1 小数。复现命令为 `python -m perihelion.evaluation run-all --output docs/studio-v4.1/BENCHMARK_REPORT.md`。

录制回放取自本机带制作回执的派发与结果事件，仅保留匿名编号、事件顺序及终态。终态一致率衡量编排回放。隔离实验 paired 项验证确定性桩的配对方向。

合成修复只衡量静态复验。调用统计按确定性修复桩的实际调用计数。字节节省按相同夹具的角色契约与 JSON 比较，整组基线包含分镜和旧源码。估算范围限于文本输入。

历史数据使用同一 Top 10 池内的动作与口播通道。adapt、partial_adapt 分别计 2、1，明确否决、仅风格或仅叠加计 0，未评与未决保留未知。Top 3 指标要求前三项均已判断，NDCG 要求整池已判且有正例。local_ms 仅计本地排名回放或融合，Qwen3 使用已有排序。fallback 模拟重排不可用。

## recorded-replay · recorded_replay

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|terminal_states|11.000000|11|11|0|1.000000|

## policy · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|policy|22.000000|22|22|0|1.000000|

## focus-routing · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|off|8.000000|12|12|0|0.666667|
|—|always|4.000000|12|12|0|0.333333|
|—|material_focus|12.000000|12|12|0|1.000000|

## repair-bench · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|routing|30.000000|30|30|0|1.000000|
|—|rejection|45.000000|45|45|0|1.000000|
|—|false_invocation|0.000000|15|15|0|0.000000|
|—|one_pass|15.000000|15|15|0|1.000000|
|—|bytes_saved|16411.000000|27795|27795|0|0.590430|

## retrieval-ablation · historical_reviewed

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|cosine|Hit@1|11.000000|14|15|1|0.785714|
|cosine|Hit@3|12.000000|14|15|1|0.857143|
|cosine|MRR@3|11.500000|14|15|1|0.821429|
|cosine|Pool-NDCG@3|2.234639|3|15|12|0.744880|
|cosine|local_ms|0.004700|15|15|0|0.000313|
|cosine|empty|0.000000|15|15|0|0.000000|
|asr|Hit@1|10.000000|14|15|1|0.714286|
|asr|Hit@3|11.000000|13|15|2|0.846154|
|asr|MRR@3|10.000000|13|15|2|0.769231|
|asr|Pool-NDCG@3|2.530721|3|15|12|0.843574|
|asr|local_ms|0.005100|15|15|0|0.000340|
|asr|empty|0.000000|15|15|0|0.000000|
|rrf10|Hit@1|11.000000|14|15|1|0.785714|
|rrf10|Hit@3|12.000000|14|15|1|0.857143|
|rrf10|MRR@3|11.500000|14|15|1|0.821429|
|rrf10|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|rrf10|local_ms|0.178400|15|15|0|0.011893|
|rrf10|empty|0.000000|15|15|0|0.000000|
|rrf60|Hit@1|11.000000|14|15|1|0.785714|
|rrf60|Hit@3|12.000000|14|15|1|0.857143|
|rrf60|MRR@3|11.500000|14|15|1|0.821429|
|rrf60|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|rrf60|local_ms|0.165500|15|15|0|0.011033|
|rrf60|empty|0.000000|15|15|0|0.000000|
|weighted|Hit@1|11.000000|14|15|1|0.785714|
|weighted|Hit@3|12.000000|14|15|1|0.857143|
|weighted|MRR@3|11.500000|14|15|1|0.821429|
|weighted|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|weighted|local_ms|0.169000|15|15|0|0.011267|
|weighted|empty|0.000000|15|15|0|0.000000|
|qwen3|Hit@1|9.000000|14|15|1|0.642857|
|qwen3|Hit@3|11.000000|12|15|3|0.916667|
|qwen3|MRR@3|9.500000|12|15|3|0.791667|
|qwen3|Pool-NDCG@3|2.296082|3|15|12|0.765361|
|qwen3|local_ms|0.019100|15|15|0|0.001273|
|qwen3|empty|0.000000|15|15|0|0.000000|
|fallback|Hit@1|11.000000|14|15|1|0.785714|
|fallback|Hit@3|12.000000|14|15|1|0.857143|
|fallback|MRR@3|11.500000|14|15|1|0.821429|
|fallback|Pool-NDCG@3|2.234639|3|15|12|0.744880|
|fallback|local_ms|0.004000|15|15|0|0.000267|
|fallback|empty|0.000000|15|15|0|0.000000|

### 按表达结构配对 · MRR@3 相对 cosine

|方法|切片|胜|平|负|可判|适用|未知|
|---|---|---:|---:|---:|---:|---:|---:|
|cosine|contrast|0|3|0|3|3|0|
|cosine|selection|0|3|0|3|3|0|
|cosine|steps|0|3|0|3|3|0|
|cosine|composition|0|2|0|2|3|1|
|cosine|demo|0|3|0|3|3|0|
|asr|contrast|0|2|1|3|3|0|
|asr|selection|0|3|0|3|3|0|
|asr|steps|0|2|0|2|3|1|
|asr|composition|0|2|0|2|3|1|
|asr|demo|0|3|0|3|3|0|
|rrf10|contrast|0|3|0|3|3|0|
|rrf10|selection|0|3|0|3|3|0|
|rrf10|steps|0|3|0|3|3|0|
|rrf10|composition|0|2|0|2|3|1|
|rrf10|demo|0|3|0|3|3|0|
|rrf60|contrast|0|3|0|3|3|0|
|rrf60|selection|0|3|0|3|3|0|
|rrf60|steps|0|3|0|3|3|0|
|rrf60|composition|0|2|0|2|3|1|
|rrf60|demo|0|3|0|3|3|0|
|weighted|contrast|0|3|0|3|3|0|
|weighted|selection|0|3|0|3|3|0|
|weighted|steps|0|3|0|3|3|0|
|weighted|composition|0|2|0|2|3|1|
|weighted|demo|0|3|0|3|3|0|
|qwen3|contrast|0|3|0|3|3|0|
|qwen3|selection|0|3|0|3|3|0|
|qwen3|steps|0|2|0|2|3|1|
|qwen3|composition|0|1|1|2|3|1|
|qwen3|demo|0|1|1|2|3|1|
|fallback|contrast|0|3|0|3|3|0|
|fallback|selection|0|3|0|3|3|0|
|fallback|steps|0|3|0|3|3|0|
|fallback|composition|0|2|0|2|3|1|
|fallback|demo|0|3|0|3|3|0|

### 失败案例

|查询|方法|原因|
|---|---|---|
|q03|asr|positive_demoted|
|q11|qwen3|positive_demoted|
|q13|cosine|no_positive_top3|
|q13|asr|no_positive_top3|
|q13|rrf10|no_positive_top3|
|q13|rrf60|no_positive_top3|
|q13|weighted|no_positive_top3|
|q13|fallback|no_positive_top3|
|q14|qwen3|positive_demoted|
|q15|cosine|no_positive_top3|
|q15|asr|no_positive_top3|
|q15|rrf10|no_positive_top3|
|q15|rrf60|no_positive_top3|
|q15|weighted|no_positive_top3|
|q15|qwen3|no_positive_top3|
|q15|fallback|no_positive_top3|

## isolation · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|contamination|4.000000|4|4|0|1.000000|
|—|paired|1.000000|1|1|0|1.000000|
