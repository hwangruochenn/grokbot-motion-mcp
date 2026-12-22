# Perihelion V4.3 基准

每项显示实测分子、有效分母、适用数及未知数。比率采用 0–1 小数。复现命令为 `python -m perihelion.evaluation run-all --output docs/studio-v4.1/BENCHMARK_REPORT.md`。

录制回放取自本机带制作回执的派发与结果事件，仅保留匿名编号、事件顺序及终态。终态一致率衡量编排回放。隔离实验 paired 项验证确定性桩的配对方向。

合成修复只衡量静态复验。调用统计按确定性修复桩的实际调用计数。字节节省按相同夹具的角色契约与 JSON 比较，整组基线包含分镜和旧源码。估算范围限于文本输入。

历史数据使用同一 Top 10 池内的动作与口播通道。adapt、partial_adapt 分别计 2、1，明确否决、仅风格或仅叠加计 0，未评与未决保留未知。Top 3 指标要求前三项均已判断，NDCG 要求整池已判且有正例。local_ms 仅计本地排名回放或融合，Qwen3 使用已有排序。fallback 模拟重排不可用。

校准以故障为正类，弃判率分母排除不适用项。矩阵计数、拒绝数和毫秒分位数按原值展示。几何与时序来自结构化夹具，未测 OCR 或审美。

配额实验固定 10 个查询，每个查询的理想排序取自合并前 15 项。Full 指标以全部查询为分母。局部首项插入第 3 位，非零配额的差别主要体现在 Top 10。选段实验使用 10 个查询和 6 个单位向量原型，Chart-block 仅统计 4 条日期或版本负例的门控拦截，不含远程精排。

## grader-calibration · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|—|TP|10.000000|1|1|0|10.000000|
|—|FP|0.000000|1|1|0|0.000000|
|—|FN|0.000000|1|1|0|0.000000|
|—|TN|10.000000|1|1|0|10.000000|
|—|Precision|10.000000|10|10|0|1.000000|
|—|Recall|10.000000|10|10|0|1.000000|
|—|Abstention|3.000000|23|23|0|0.130435|

## partial-slots · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|0|Full-Hit@1|1.000000|10|10|0|0.100000|
|0|Full-Hit@3|4.000000|10|10|0|0.400000|
|0|Any-Hit@3|4.000000|10|10|0|0.400000|
|0|Pool-NDCG@3|2.652226|10|10|0|0.265223|
|0|Any-Hit@10|6.000000|10|10|0|0.600000|
|0|Full-Hit@10|6.000000|10|10|0|0.600000|
|2|Full-Hit@1|1.000000|10|10|0|0.100000|
|2|Full-Hit@3|3.000000|10|10|0|0.300000|
|2|Any-Hit@3|5.000000|10|10|0|0.500000|
|2|Pool-NDCG@3|3.289932|10|10|0|0.328993|
|2|Any-Hit@10|8.000000|10|10|0|0.800000|
|2|Full-Hit@10|5.000000|10|10|0|0.500000|
|3|Full-Hit@1|1.000000|10|10|0|0.100000|
|3|Full-Hit@3|3.000000|10|10|0|0.300000|
|3|Any-Hit@3|5.000000|10|10|0|0.500000|
|3|Pool-NDCG@3|3.289932|10|10|0|0.328993|
|3|Any-Hit@10|9.000000|10|10|0|0.900000|
|3|Full-Hit@10|5.000000|10|10|0|0.500000|
|5|Full-Hit@1|1.000000|10|10|0|0.100000|
|5|Full-Hit@3|3.000000|10|10|0|0.300000|
|5|Any-Hit@3|5.000000|10|10|0|0.500000|
|5|Pool-NDCG@3|3.289932|10|10|0|0.328993|
|5|Any-Hit@10|9.000000|10|10|0|0.900000|
|5|Full-Hit@10|4.000000|10|10|0|0.400000|

## clip-rrf · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|Lexical|Hit@1|5.000000|10|10|0|0.500000|
|Lexical|Hit@3|6.000000|10|10|0|0.600000|
|Lexical|MRR@3|5.500000|10|10|0|0.550000|
|Lexical|Chart-block|4.000000|4|4|0|1.000000|
|Intent|Hit@1|6.000000|10|10|0|0.600000|
|Intent|Hit@3|6.000000|10|10|0|0.600000|
|Intent|MRR@3|6.000000|10|10|0|0.600000|
|Intent|Chart-block|4.000000|4|4|0|1.000000|
|Visual|Hit@1|6.000000|10|10|0|0.600000|
|Visual|Hit@3|6.000000|10|10|0|0.600000|
|Visual|MRR@3|6.000000|10|10|0|0.600000|
|Visual|Chart-block|4.000000|4|4|0|1.000000|
|Motion|Hit@1|6.000000|10|10|0|0.600000|
|Motion|Hit@3|6.000000|10|10|0|0.600000|
|Motion|MRR@3|6.000000|10|10|0|0.600000|
|Motion|Chart-block|4.000000|4|4|0|1.000000|
|RRF|Hit@1|9.000000|10|10|0|0.900000|
|RRF|Hit@3|10.000000|10|10|0|1.000000|
|RRF|MRR@3|9.500000|10|10|0|0.950000|
|RRF|Chart-block|4.000000|4|4|0|1.000000|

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

## memory-budget · synthetic_fixture

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|legacy_top3|target_rule_recall|16.000000|33|33|0|0.484848|
|legacy_top3|pinned_retention_rate|9.000000|11|11|0|0.818182|
|legacy_top3|effective_budget_utilization|450.000000|10800|10800|0|0.041667|
|legacy_top3|over_budget_rate|3.000000|15|15|0|0.200000|
|legacy_top3|synonym_recall|0.000000|3|3|0|0.000000|
|legacy_top3|gate_accuracy|3.000000|3|3|0|1.000000|
|tiered_utility_budget|target_rule_recall|33.000000|33|33|0|1.000000|
|tiered_utility_budget|pinned_retention_rate|11.000000|11|11|0|1.000000|
|tiered_utility_budget|effective_budget_utilization|822.000000|10800|10800|0|0.076111|
|tiered_utility_budget|over_budget_rate|0.000000|15|15|0|0.000000|
|tiered_utility_budget|synonym_recall|3.000000|3|3|0|1.000000|
|tiered_utility_budget|gate_accuracy|3.000000|3|3|0|1.000000|

15 个合成镜头，五类各三例。synonym_recall 仅统计携带结构化标签的同义表述。召回与保留按规则汇总。有效利用率为命中目标的软规则净字节 / (720 × 镜头数)。旧法不限字节，另计超预算镜头比例。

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
|cosine|local_ms|0.005500|15|15|0|0.000367|
|cosine|empty|0.000000|15|15|0|0.000000|
|asr|Hit@1|10.000000|14|15|1|0.714286|
|asr|Hit@3|11.000000|13|15|2|0.846154|
|asr|MRR@3|10.000000|13|15|2|0.769231|
|asr|Pool-NDCG@3|2.530721|3|15|12|0.843574|
|asr|local_ms|0.006900|15|15|0|0.000460|
|asr|empty|0.000000|15|15|0|0.000000|
|rrf10|Hit@1|11.000000|14|15|1|0.785714|
|rrf10|Hit@3|12.000000|14|15|1|0.857143|
|rrf10|MRR@3|11.500000|14|15|1|0.821429|
|rrf10|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|rrf10|local_ms|0.213500|15|15|0|0.014233|
|rrf10|empty|0.000000|15|15|0|0.000000|
|rrf60|Hit@1|11.000000|14|15|1|0.785714|
|rrf60|Hit@3|12.000000|14|15|1|0.857143|
|rrf60|MRR@3|11.500000|14|15|1|0.821429|
|rrf60|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|rrf60|local_ms|0.166900|15|15|0|0.011127|
|rrf60|empty|0.000000|15|15|0|0.000000|
|weighted|Hit@1|11.000000|14|15|1|0.785714|
|weighted|Hit@3|12.000000|14|15|1|0.857143|
|weighted|MRR@3|11.500000|14|15|1|0.821429|
|weighted|Pool-NDCG@3|2.765361|3|15|12|0.921787|
|weighted|local_ms|0.147900|15|15|0|0.009860|
|weighted|empty|0.000000|15|15|0|0.000000|
|qwen3|Hit@1|9.000000|14|15|1|0.642857|
|qwen3|Hit@3|11.000000|12|15|3|0.916667|
|qwen3|MRR@3|9.500000|12|15|3|0.791667|
|qwen3|Pool-NDCG@3|2.296082|3|15|12|0.765361|
|qwen3|local_ms|0.018800|15|15|0|0.001253|
|qwen3|empty|0.000000|15|15|0|0.000000|
|fallback|Hit@1|11.000000|14|15|1|0.785714|
|fallback|Hit@3|12.000000|14|15|1|0.857143|
|fallback|MRR@3|11.500000|14|15|1|0.821429|
|fallback|Pool-NDCG@3|2.234639|3|15|12|0.744880|
|fallback|local_ms|0.004100|15|15|0|0.000273|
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

## live-codex · live_codex_verified

|方法|指标|分子|分母|适用|未知|结果|
|---|---|---:|---:|---:|---:|---:|
|repair|1-Pass Live Repair Rate|14.000000|15|15|0|0.933333|
|repair|Rejected count|0.000000|1|1|0|0.000000|
|repair|bytes_saved|16411.000000|27795|27795|0|0.590430|
|repair|P50 ms|11187.000000|1|1|0|11187.000000|
|repair|P95 ms|14953.000000|1|1|0|14953.000000|
|always|Focus coverage|2.000000|2|2|0|1.000000|
|always|Violation Rate|0.000000|4|4|0|0.000000|
|always|Ambient violation|0.000000|2|2|0|0.000000|
|always|Conflict violation|0.000000|2|2|0|0.000000|
|material_focus|Focus coverage|2.000000|2|2|0|1.000000|
|material_focus|Violation Rate|0.000000|4|4|0|0.000000|
|material_focus|Ambient violation|0.000000|2|2|0|0.000000|
|material_focus|Conflict violation|0.000000|2|2|0|0.000000|

模型 `gpt-6.3-astra`，已占用 27/27 次。每例独立只读会话，耗时含进程启动与回收，分位数取最近秩。修复按已派发计分，未收到结果计失败。文本字节对照同题整组 producer 提示，不代表实际账单。

分镜以动作 JSON 为准。阅读例包含放大、裁切或高亮即覆盖。背景例出现任一聚焦动作、禁缩放例出现缩放或裁切即违例。无有效动作的输出记未知。

### 所有未通过项

- R01 · transport_error PermissionError
