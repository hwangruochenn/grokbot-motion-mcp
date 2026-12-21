# V4.2 文件清单

基于 49493b16 工作区。含为通过全仓 Ruff 检查而调整的既有文件。

## 新增 · 18

- `.github/workflows/ci.yml`
- `docs/studio-v4.1/BENCHMARK_REPORT.json`
- `docs/studio-v4.1/BENCHMARK_REPORT.md`
- `docs/studio-v4.1/V42_FILES.md`
- `docs/studio-v4.1/recorded_trace.json`
- `docs/studio-v4.1/repair_bench.jsonl`
- `docs/studio-v4.1/retrieval_frozen.json`
- `src/perihelion/evaluation/__init__.py`
- `src/perihelion/evaluation/__main__.py`
- `src/perihelion/evaluation/harness.py`
- `src/perihelion/evaluation/metrics.py`
- `src/perihelion/evaluation/repair_bench.py`
- `src/perihelion/evaluation/retrieval_bench.py`
- `src/perihelion/runtime/context_budget.py`
- `tests/test_context_budget.py`
- `tests/test_evaluation_harness.py`
- `tests/test_repair_bench.py`
- `tests/test_retrieval_ablation.py`

## 修改 · 55

- `.gitignore`
- `pyproject.toml`
- `skills/repair/SKILL.md`
- `src/perihelion/motion/examples.py`
- `src/perihelion/motion/schemas.py`
- `src/perihelion/observability/v4.py`
- `src/perihelion/render/__init__.py`
- `src/perihelion/render/offline.cjs`
- `src/perihelion/render/production.py`
- `src/perihelion/render/studies.py`
- `src/perihelion/runtime/analytics.py`
- `src/perihelion/runtime/benchmark.py`
- `src/perihelion/runtime/choice_memory.py`
- `src/perihelion/runtime/clip_search.py`
- `src/perihelion/runtime/creator.html`
- `src/perihelion/runtime/creator.py`
- `src/perihelion/runtime/curated_library.py`
- `src/perihelion/runtime/design_uses.py`
- `src/perihelion/runtime/eval_insights.py`
- `src/perihelion/runtime/group_exports.py`
- `src/perihelion/runtime/group_media.py`
- `src/perihelion/runtime/langfuse_export.py`
- `src/perihelion/runtime/memory.py`
- `src/perihelion/runtime/repair.py`
- `src/perihelion/runtime/reviews.py`
- `src/perihelion/runtime/scheduler.py`
- `src/perihelion/runtime/studio.py`
- `src/perihelion/runtime/studio_engine.py`
- `src/perihelion/runtime/studio_host.py`
- `src/perihelion/runtime/style_store.py`
- `src/perihelion/runtime/taste.py`
- `src/perihelion/runtime/timeline.py`
- `src/perihelion/runtime/work_queue.py`
- `src/perihelion/runtime/workflow_v4.py`
- `tests/conftest.py`
- `tests/test_clip_search.py`
- `tests/test_curated_library.py`
- `tests/test_group_exports.py`
- `tests/test_langfuse_export.py`
- `tests/test_parallel_production.py`
- `tests/test_quick_feedback.py`
- `tests/test_semantic_handoff.py`
- `tests/test_studio_integration.py`
- `tests/test_taste.py`
- `tests/test_taste_learning.py`
- `tests/test_v41_memory.py`
- `tests/test_v41_recovery.py`
- `tests/test_v41_repair.py`
- `tests/test_v41_reviews.py`
- `tests/test_v41_timeline.py`
- `tests/test_v4_a.py`
- `tests/test_v4_d.py`
- `tests/test_visual_review.py`
- `uv.lock`
- `评测/compare_intent_asr.py`
