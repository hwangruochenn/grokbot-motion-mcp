from types import SimpleNamespace

import pytest
from test_v4_a import make
from test_v41_memory import rule, seed

from perihelion.config import Settings
from perihelion.runtime import benchmark, memory, memory_search
from perihelion.runtime import memory_routing as route


def cases():
    task = SimpleNamespace(
        inputs={
            "shots": [
                {
                    "shot_id": "s",
                    "start_ms": 0,
                    "end_ms": 3000,
                    "memory_topics": ["image", "copy"],
                    "anchors": [{"quote": "看清报告的增长倍数"}],
                    "actions": [{"action": "突出报告里的10x"}],
                }
            ]
        }
    )
    return route.shot_cases(
        {}, task, direction="", assets=[{"name": "example.png"}], notes=[], subtitles=[]
    )


def rules():
    return [
        dict(rule("report", text="突出10x"), topics=["image"], condition="报告阅读"),
        dict(rule("similar", text="放大报告"), topics=["image"], condition="阅读文献"),
        dict(rule("caption", text="标题不挡住数据"), topics=["copy"], condition="标题出现"),
        dict(rule("chart", text="对齐纵轴"), topics=["chart"], condition="图表对比"),
        rule("bound", "project", "p", "color", "蓝色"),
        rule("private", "project", "other", text="foreign"),
    ]


class Vectors:
    dim = 8

    def __init__(self):
        self.calls = []

    def embed_batch(self, texts):
        self.calls.append(texts)
        return [[1, 0] + [0] * 6 if "报告" in t or "文献" in t else [0, 1] + [0] * 6 for t in texts]


def test_direct_default_no_router_or_embeddings(tmp_path, monkeypatch):
    cfg = Settings(_env_file=None, memory_mode="direct")
    monkeypatch.setattr(memory_search.clip_search, "embeddings", lambda *a, **kw: pytest.fail())
    rows = rules() + [rule(str(i), text=("字" * 300) + str(i)) for i in range(12)]
    out = route.resolve(
        make(tmp_path),
        "direct",
        rows,
        "p",
        cases(),
        policy=route.strategy(cfg, None),
        propose=lambda _: pytest.fail(),
    )
    assert out["s"]["selection_mode"] == "direct"
    assert {r["id"] for r in out["s"]["effective"]} == {r["id"] for r in rows} - {"private"}


def test_hybrid_covers_parts_cache_isolated_and_repair(tmp_path):
    cfg = Settings(_env_file=None, memory_mode="hybrid", memory_top_k=2, embed_dim=8)
    w = make(tmp_path)
    vectors = Vectors()
    args = {"policy": route.strategy(cfg, None), "cfg": cfg, "owner": tmp_path, "embedder": vectors}
    result = route.resolve(w, "test", rules(), "p", cases(), **args)
    assert {r["id"] for r in result["s"]["effective"]} == {"report", "caption", "bound"}
    assert len(vectors.calls) == 1 and "foreign" not in str(vectors.calls)
    trace = route.read(w, "test")["retrieval"]["s"]
    assert trace["channels"]["condition"]["r1"] == pytest.approx(1)
    assert trace["channels"]["lexical"]["r0"] > 0
    assert trace["vector_error"] is None
    assert route.resolve(w, "cache", rules(), "p", cases(), **args) == result
    assert len(vectors.calls) == 1
    assert (
        route.resolve(w, "repair", rules(), "p", cases(), parent="test", policy=route.DIRECT)
        == result
    )


def test_no_vector_keeps_local_and_hard_constraints(tmp_path):
    cfg = Settings(_env_file=None, memory_mode="hybrid", memory_top_k=1, embed_api_key="")
    batch = cases()
    batch["s"]["context"]["project_instruction"] = "禁止放大"
    result = route.resolve(
        make(tmp_path), "local", rules(), "p", batch, policy=route.HYBRID, cfg=cfg, owner=tmp_path
    )
    assert result["s"]["vector_unavailable"]
    assert {r["id"] for r in result["s"]["effective"]} == {"report", "bound"}
    assert any(r["id"] == "similar" and r["reason"] == "explicit" for r in result["s"]["skipped"])


def test_one_feedback_multiple_independent_preferences(tmp_path):
    evidence = seed(tmp_path)
    for target, topics, desired in [
        ("wording", ["copy"], "去掉内部注释"),
        ("visibility", ["annotation", "image"], "隐藏截图外框"),
    ]:
        memory.decide(
            tmp_path,
            "p",
            memory.Decision(
                op="confirm", evidence_ids=[evidence], target=target, topics=topics, desired=desired
            ),
        )
    assert {r["target"] for r in memory.catalog(tmp_path, None)} == {"wording", "visibility"}


def test_separate_selection_metrics():
    rows = [
        {
            "track": "memory_route",
            "route_status": m,
            "vote": {"value": "applicable"},
            "prediction": {"selected": m == "direct", "decision": "apply"},
        }
        for m in ("direct", "hybrid")
    ]
    metrics = benchmark.routing_metrics(rows, [])
    assert metrics["paired"] == 0
    assert metrics["selection"]["direct"]["recall"] == 1
    assert metrics["selection"]["hybrid"]["recall"] == 0


def test_problem_is_searchable_without_replaying_entire_feedback(tmp_path):
    evidence = seed(tmp_path)
    for problem, desired in [("标题挡住数字", "标题移到左侧"), ("素材失真", "保留原比例")]:
        memory.decide(
            tmp_path,
            "p",
            memory.Decision(
                op="confirm",
                evidence_ids=[evidence],
                scope="global",
                tier="archive",
                problem=problem,
                desired=desired,
            ),
        )
    entries = memory.catalog(tmp_path, None)
    batch = cases()
    batch["s"]["context"]["group_instruction"] = "别挡住数字"
    cfg = Settings(_env_file=None, memory_mode="hybrid", memory_top_k=1, embed_api_key="")
    result = route.resolve(
        object(), "example", entries, "p", batch, policy=route.HYBRID, cfg=cfg, owner=tmp_path
    )
    (chosen,) = result["s"]["effective"]
    assert chosen["desired"] == "标题移到左侧"
    assert "evidence" not in chosen
