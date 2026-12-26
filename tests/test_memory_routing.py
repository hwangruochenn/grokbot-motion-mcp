from types import SimpleNamespace

import pytest
from test_v4_a import done, make, ready
from test_v41_memory import rule

from perihelion.projects.alignment import Subtitle
from perihelion.runtime import memory, memory_routing, studio_engine
from perihelion.runtime.context_budget import pack
from perihelion.runtime.store import Store
from perihelion.runtime.workflow_v4 import Workflow

pytest_plugins = ["test_v41_experiments"]


def test_producer_uses_semantic_selection_and_captures_original_input(tmp_path, monkeypatch):
    w = make(tmp_path)
    (task,) = ready(w)
    entries = [
        dict(rule("color", target="color", text="蓝色配色"), condition="科技产品"),
        dict(rule("layout", target="layout", text="横向对比条"), condition="比较多个数值"),
        rule("foreign", scope="project", selector="other", text="其他项目"),
    ]
    monkeypatch.setattr(memory, "catalog", lambda *_: entries)
    monkeypatch.setattr("perihelion.render.freeform.render_scene", lambda *a, **kw: done(task))
    calls = []

    def route(worker, folder, role, data, attempt):
        calls.append(role)
        assert memory_routing.read(w, task.attempt_id)["status"] == "pending"
        (case,) = data["cases"]
        assert case["narration"] == "比较两种工具的耗时"
        assert case["project_instruction"] == "" and case["group_instruction"] == ""
        assert {r["id"] for r in case["candidate_memories"]} == {"color", "layout"}
        return {"decisions": [{"candidate_id": r["candidate_id"],
                               "decision": "apply" if r["id"] == "layout" else "skip", "reason": "测试"}
                              for r in case["candidate_memories"]]}

    def producer(worker, folder, role, data, attempt):
        calls.append(role)
        prompt, _ = pack("", data)
        assert "横向对比条" in prompt and "蓝色配色" not in prompt and "其他项目" not in prompt
        return {"html": "<div>video</div>"}

    studio_engine.render(w, tmp_path, task, None, producer, route_model=route,
                         routing_subtitles=[Subtitle(id="s", text="比较两种工具的耗时", start_ms=0, end_ms=100)])
    assert calls == ["memory_router", "producer"]
    saved = memory_routing.read(w, task.attempt_id)
    assert saved["status"] == "semantic" and saved["latency_ms"] is not None
    assert {r["id"] for r in saved["baseline"]["0"]["effective"]} == {"color", "layout"}
    assert [r["id"] for r in saved["actual"]["0"]["effective"]] == ["layout"]
    assert memory.contexts(w)[0]["items"] == saved["actual"]


def cases_for(instruction="禁止放大，保留全图"):
    shots = [{"shot_id": sid, "start_ms": i * 100, "end_ms": (i + 1) * 100,
              "anchors": [{"quote": quote}], "actions": [{"action": quote}]}
             for i, (sid, quote) in enumerate((("s1", "显示地图上的站点"), ("s2", "展示结论标题")))]
    task = SimpleNamespace(group_id="g", plan_revision_id="plan", input_digest="input",
                           inputs={"shots": shots, "instruction": instruction})
    cases = memory_routing.shot_cases({"project_id": "p"}, task, direction="",
                                     assets=[{"id": "map", "name": "地图.png", "sha256": "sha"}],
                                     notes=(), subtitles=())
    return task, cases


def test_per_shot_decisions_guard_and_frozen_repair(tmp_path):
    w = make(tmp_path)
    task, cases = cases_for()
    entries = [dict(rule("zoom", target="focus", text="放大站点"), routing="material_focus"),
               rule("highlight", target="color", text="以橙色高亮站点")]
    calls = []

    def propose(request):
        calls.append(request)
        return {"decisions": [{"candidate_id": r["candidate_id"], "reason": "测试",
                               "decision": "apply" if c["shot_id"] == "s1" else "skip"}
                              for c in request["cases"] for r in c["candidate_memories"]]}

    first = memory_routing.resolve(w, "attempt", entries, "p", cases, task=task, propose=propose)
    assert [r["id"] for r in first["s1"]["effective"]] == ["highlight"]
    assert first["s2"]["effective"] == []
    saved = memory_routing.read(w, "attempt")
    zoom = next(r for r in saved["decisions"].values() if r.get("guard") == "explicit" and r.get("model_decision") == "apply")
    assert zoom["decision"] == "skip"
    assert memory_routing.resolve(w, "attempt", entries, "p", cases, task=task, propose=propose) == first
    assert memory_routing.resolve(w, "repair", entries, "p", cases, task=task, parent="attempt", propose=propose) == first
    assert len(calls) == 1 and memory_routing.read(w, "repair")["status"] == "inherited"

    _, nuanced = cases_for("禁止放大标题，但地图站点可以放大")
    assert memory_routing.guard(entries[0], nuanced["s1"]["context"]) is None


def test_invalid_or_interrupted_route_does_not_retry(tmp_path):
    w = make(tmp_path)
    task, cases = cases_for("")
    entries = [rule("layout", target="layout", text="对比布局")]
    calls = []

    def interrupted(request):
        calls.append(request)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        memory_routing.resolve(w, "attempt", entries, "p", cases, task=task, propose=interrupted)
    assert memory_routing.read(w, "attempt")["status"] == "pending"
    result = memory_routing.resolve(w, "attempt", entries, "p", cases, task=task, propose=interrupted)
    assert len(calls) == 1 and result["s1"]["effective"]
    assert memory_routing.read(w, "attempt")["error"] == "interrupted_route"
    memory_routing.resolve(w, "bad", entries, "p", cases, task=task,
                           propose=lambda _: {"decisions": [{"candidate_id": "invented", "decision": "skip", "reason": ""}]})
    assert memory_routing.read(w, "bad")["status"] == "fallback"


def test_real_route_review_hides_predictions_and_scores_same_labeled_cases(studio):
    root, w, client, path = studio
    task, cases = cases_for("")
    entries = [rule("layout", target="layout", text="多项数据使用对比布局")]

    def propose(request):
        return {"decisions": [{"candidate_id": r["candidate_id"],
                               "decision": "apply" if c["shot_id"] == "s1" else "skip", "reason": "测试"}
                              for c in request["cases"] for r in c["candidate_memories"]],
                "runtime": {"model": "test", "usage": {"totalTokens": 120, "cachedInputTokens": 40}}}
    for ref in ("attempt", "duplicate"):
        memory_routing.resolve(w, ref, entries, root.name, cases, task=task, propose=propose)
    endpoint = path + "/bench"
    data = client.get(endpoint).json()
    rows = [row for row in data["rows"] if row["track"] == "memory_route"]
    assert len(rows) == 2 and all("prediction" not in r for r in rows)
    assert data["metrics"]["routing"]["paired"] == 0
    for row in rows:
        value = "applicable" if row["title"].endswith("s1") else "not_applicable"
        assert client.post(endpoint + "/label", json={"item": row["item"], "version": 0, "value": value}).status_code == 200
    data = client.get(endpoint).json()
    scores = data["metrics"]["routing"]
    assert scores["paired"] == 2 and scores["legacy"]["accuracy"] == .5
    assert scores["semantic"]["accuracy"] == scores["semantic"]["f1"] == 1
    assert scores["legacy"]["false_positive_rate"] == 1 and scores["semantic"]["false_positive_rate"] == 0
    assert scores["calls"] == scores["usage_reported_calls"] == 2 and scores["total_tokens"] == 240
    assert all("prediction" in r for r in data["rows"] if r["track"] == "memory_route")
    report = client.post(endpoint + "/freeze").json()
    frozen = client.get(endpoint + "/reports/" + report["id"]).json()
    assert frozen["metrics"]["routing"] == scores
    assert len(frozen["memory_route_snapshots"]) == 2 and "memory_route_snapshots" not in data

    other = root.parent / ("e" * 32)
    other_w = Workflow(Store(other), other.name, other.name, other.name)
    (other / "brief.json").write_text("{}")
    memory_routing.resolve(other_w, "attempt", entries, other.name, cases, task=task, propose=propose)
    all_data = client.get(endpoint + "?all_routes=true").json()
    assert all_data["owner_routing"]["projects"] == 2
    assert all_data["owner_routing"]["paired"] == 2 and all_data["owner_routing"]["total"] == 4
    assert all_data["owner_routing"]["calls"] == 3


def test_hybrid_filters_only_decisive_candidates(tmp_path):
    w = make(tmp_path)
    task, cases = cases_for("禁止放大")
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus")
    palette = rule("palette", target="color", text="蓝色")
    requests = []

    def propose(data):
        requests.append(data)
        return {"decisions": [{"candidate_id": r["candidate_id"], "decision": "apply", "reason": "匹配"}
                              for case in data["cases"] for r in case["candidate_memories"]]}

    result = memory_routing.resolve(w, "mix", [zoom, palette], "p", cases, task=task, propose=propose)
    assert len(requests) == 1
    for case in requests[0]["cases"]:
        assert [r["id"] for r in case["candidate_memories"]] == ["palette"]
        assert [r["id"] for r in result[case["shot_id"]]["effective"]] == ["palette"]
    saved = memory_routing.read(w, "mix")
    assert len(saved["local_ids"]) == 2
    assert len(saved["decisions"]) == 4
    memory_routing.resolve(w, "local", [zoom], "p", cases, task=task, propose=propose)
    assert len(requests) == 1
    assert memory_routing.read(w, "local")["status"] == "local"


@pytest.mark.parametrize("instruction,expected", [
    ("过去禁止放大邀请函的规则这次作废，把地点放到最大", True),
    ("除了站点，其他内容一律禁止放大", True),
    ("请读清标题，但禁止缩放或裁切。", False),
    ("全程维持原大小，观众需要看清站点", False),
])
def test_model_review_and_guard(tmp_path, instruction, expected):
    w = make(tmp_path)
    task, cases = cases_for(instruction)
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus")

    def propose(data):
        return {"decisions": [{"candidate_id": r["candidate_id"], "decision": "apply", "reason": "匹配"}
                              for case in data["cases"] for r in case["candidate_memories"]]}

    result = memory_routing.resolve(w, "guard", [zoom], "p", cases, task=task, propose=propose)
    assert memory_routing.read(w, "guard")["status"] == "semantic"
    assert bool(result["s1"]["effective"]) == expected


def test_hybrid_local_apply_and_safe_failure(tmp_path):
    w = make(tmp_path)
    task, cases = cases_for("放大站点")
    cases.pop("s2")
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus")
    result = memory_routing.resolve(w, "apply", [zoom], "p", cases, task=task, propose=lambda _: pytest.fail())
    assert result["s1"]["effective"]
    conditional = dict(zoom, exception="站点太多时不放大")
    result = memory_routing.resolve(w, "failed", [conditional], "p", cases, task=task, propose=lambda _: {})
    assert not result["s1"]["effective"]
    assert memory_routing.read(w, "failed")["status"] == "fallback"


def test_planning_and_local_metrics(studio):
    root, w, client, path = studio
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus")
    cases = memory_routing.segment_cases([{"segment_id": "a", "subtitle_ids": []}], [], {"a": []}, "禁止缩放")
    result = memory_routing.resolve(w, "plan", [zoom], root.name, cases, propose=lambda _: pytest.fail())
    assert not result["a"]["effective"]
    task, cases = cases_for("仅作背景")
    memory_routing.resolve(w, "shot", [zoom], root.name, cases, task=task, propose=lambda _: pytest.fail())
    endpoint = path + "/bench"
    data = client.get(endpoint).json()
    metrics = data["metrics"]["routing"]
    assert metrics["local_cases"] == 2 and metrics["calls"] == 0
    row = next(x for x in data["rows"] if x["track"] == "memory_route")
    assert "prediction" not in row
    vote = {"item": row["item"], "version": 0, "value": "not_applicable"}
    assert client.post(endpoint + "/label", json=vote).status_code == 200
    metrics = client.get(endpoint).json()["metrics"]["routing"]
    assert metrics["paired"] == 1 and metrics["semantic"]["accuracy"] == 1


def test_uncertain_focus_and_named_asset_restriction(tmp_path):
    w = make(tmp_path)
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus")

    def uncertain(request):
        return {"decisions": [{"candidate_id": row["candidate_id"], "decision": "uncertain", "reason": "不确定"}
                              for case in request["cases"] for row in case["candidate_memories"]]}

    task, cases = cases_for("地图全程维持原大小，观众需要看清站点")
    assert memory_routing.guard(zoom, cases["s1"]["context"]) == "explicit"
    task, cases = cases_for("")
    result = memory_routing.resolve(w, "maybe", [zoom], "p", cases, task=task, propose=uncertain)
    assert not result["s1"]["effective"]
    decision = memory_routing.read(w, "maybe")["decisions"]["r0"]
    assert decision["source"] == "fallback" and decision["model_decision"] == "uncertain"


def test_old_attempt_retains_its_policy_on_repair(tmp_path, monkeypatch):
    w = make(tmp_path)
    task, cases = cases_for("仅作背景")
    entries = [rule("layout", target="layout", text="分栏")]
    with monkeypatch.context() as patch:
        patch.setattr(memory_routing, "POLICY", "memory-router.v1")
        old = memory_routing.resolve(w, "old", entries, "p", cases, task=task)
    assert memory_routing.resolve(w, "old", entries, "p", cases, task=task) == old
    inherited = memory_routing.resolve(w, "repair-old", entries, "p", cases, task=task,
                                       parent="old", propose=lambda _: pytest.fail())
    assert inherited == old


@pytest.mark.parametrize("instruction,expected", [
    ("地图禁止放大，请用箭头标记站点", "skip"),
    ("地图只做装饰，别让它抢走注意力", "skip"),
    ("放大地图上的站点", "apply"),
    ("地图禁止放大的旧要求作废，请放大站点", None),
    ("地图只做装饰，随后放大站点", None),
    ("放大地图的标题", None),
])
def test_local_gate_respects_material_identity(instruction, expected):
    _, cases = cases_for(instruction)
    context = cases["s1"]["context"]
    zoom = dict(rule("zoom", text="放大站点"), routing="material_focus", condition="", exception="")
    vote = memory_routing.local_decision(zoom, context, True)
    assert (vote and vote["decision"]) == expected
    context["materials"].append({"name": "票据.png"})
    assert memory_routing.local_decision(zoom, context, True) is None


def test_topics_before_router_and_priority_after_applicability(tmp_path):
    w = make(tmp_path)
    task, _ = cases_for("")
    first, second = task.inputs["shots"]
    first["memory_topics"] = ["image", "motion"]
    second["memory_topics"] = ["font"]
    cases = memory_routing.shot_cases({"project_id": "p"}, task, direction="", assets=[],
                                      notes=(), subtitles=())
    entries = [
        dict(rule("report"), topics=["image"], condition="读报告"),
        dict(rule("button"), topics=["image"], condition="软件演示"),
        dict(rule("local", "project", "p"), topics=["image"], condition="操作教程"),
        dict(rule("animate", target="motion"), topics=["image", "motion"]),
        dict(rule("font", target="layout"), topics=["font"]),
        rule("general", target="color"),
        rule("other", "project", "q"),
    ]
    seen = []

    def propose(payload):
        seen.append([[r["id"] for r in c["candidate_memories"]] for c in payload["cases"]])
        return {"decisions": [
            {"candidate_id": r["candidate_id"], "reason": "测试",
                 "decision": "skip" if r["id"] in ("local", "button") else "apply"}
            for c in payload["cases"] for r in c["candidate_memories"]]}

    result = memory_routing.resolve(w, "topics", entries, "p", cases, task=task, propose=propose)
    assert seen == [[["report", "button", "local", "animate", "general"], ["font", "general"]]]
    assert {r["id"] for r in result["s1"]["effective"]} == {"report", "animate", "general"}
    assert {r["id"] for r in result["s2"]["effective"]} == {"font", "general"}
    assert any(r["reason"] == "topic" for r in result["s2"]["skipped"])


def test_topic_planning_unknown_and_compatible_actions(tmp_path):
    w = make(tmp_path)
    entries = [dict(rule("a", text="放大数字"), topics=["image"]),
               dict(rule("b", text="加亮数字"), topics=["image"])]
    cases = memory_routing.segment_cases(
        [{"segment_id": "s", "subtitle_ids": [], "memory_topics": ["font"]},
         {"segment_id": "old", "subtitle_ids": []}], [], {"s": [], "old": []}, "")

    def propose(payload):
        (case,) = payload["cases"]
        assert case["shot_id"] == "old"
        return {"decisions": [{"candidate_id": r["candidate_id"], "reason": "兼容", "decision": "apply"}
                              for r in case["candidate_memories"]]}

    result = memory_routing.resolve(w, "plan-topics", entries, "p", cases, propose=propose)
    assert not result["s"]["effective"]
    assert len(result["old"]["effective"]) == 2


def test_topic_storage_and_no_call_on_miss(tmp_path):
    from test_v41_memory import seed

    evidence = seed(tmp_path)
    memory.decide(tmp_path, "p", memory.Decision(op="confirm", evidence_ids=[evidence],
                  topics=["font", "font"], desired="标题用粗体"))
    entries = memory.catalog(tmp_path, None)
    assert entries[0]["topics"] == ["font"]
    cases = {"s": {"match": {"topics": ["image"]}, "context": {}}}
    result = memory_routing.resolve(object(), "r", entries, "p", cases, propose=lambda _: pytest.fail())
    assert result["s"]["route_candidates"] == []
