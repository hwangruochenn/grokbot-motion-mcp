import json
from types import SimpleNamespace

import httpx
import pytest

from perihelion.config import Settings
from perihelion.motion.inputs import ranked
from perihelion.motion.planner import Batch, compile_plan, model_input, offline, online
from perihelion.motion.schemas import Context, Options, Phase, Reference
from perihelion.projects.alignment import Subtitle
from perihelion.projects.intent_analysis import IntentModel


@pytest.fixture
def ctx():
    def phase(i, start, text, focus):
        return Phase(
            id=f"B{i}",
            line=Subtitle(id=f"s{i}", text=text, start_ms=start, end_ms=start + 3000),
            goal=text,
            quote="乙",
            at_ms=start + 500,
            overview=not focus,
            focus=focus,
        )

    ref = Reference(
        uid="test",
        content_hash="v1",
        title="目录",
        preview=None,
        materials=[],
        actions=[{"action": a, "cue": "c"} for a in ["首卡出现", "横排", "提示", "放大"]],
    )
    return Context(
        key="memory",
        title="三项",
        project_id="demo",
        source_revision=0,
        intent_run_id=0,
        start_ms=12000,
        end_ms=18000,
        base_kind="background",
        entities={"a": "甲", "b": "乙", "c": "丙"},
        refs={"R1": ref},
        phases=[phase(1, 12000, "甲乙丙", None), phase(2, 15000, "看乙", "b")],
    )


@pytest.mark.parametrize("variant", [0, 1, 2])
@pytest.mark.parametrize("focus", ["b", "c", None])
def test_variants(ctx, variant, focus):
    p = ctx.phases[-1]
    p.focus = focus
    p.overview = not focus
    if focus == "c":
        p.line.text = "看丙"
        p.quote = "丙"
    plan = compile_plan(ctx, *offline(ctx, variant))
    assert plan.exit_state.focus == focus and plan.status == "proposed"
    assert plan.actions[0].start_ms == 500
    if focus:
        assert plan.actions[-1].start_ms == 3500


@pytest.mark.parametrize(
    "fault",
    [
        "focus",
        "late",
        "dependency",
        "source",
        "custom",
        "missing",
        "material",
        "anchor",
        "duplicate",
    ],
)
def test_reject(ctx, fault):
    b, c = offline(ctx, 1)
    first, mid, last = c.moves
    if fault == "focus":
        last.targets = ["a"]
    if fault == "late":
        first.duration_ms = 4000
    if fault == "dependency":
        mid.after = last.action_id
    if fault == "source":
        last.sources[0].indices = [9]
    if fault == "custom":
        last.op = "custom"
    if fault == "missing":
        last.targets = ["x"]
    if fault == "material":
        first.needs = ["image"]
    if fault == "anchor":
        ctx.phases[0].at_ms = None
        ctx.phases[0].line.text = "乙乙"
    if fault == "duplicate":
        last.action_id = mid.action_id
    with pytest.raises(ValueError):
        compile_plan(ctx, b, c)


def test_qwen_transport_repair(ctx):
    pairs = [offline(ctx, i) for i in range(3)]
    boards = Options(boards=[b for b, c in pairs])
    batch = Batch(plans=[c for b, c in pairs])
    replies = iter(["{}", boards.model_dump_json(), batch.model_dump_json()])

    def handler(req):
        body = json.loads(req.content)
        assert body["response_format"]["type"] == "json_schema"
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    trace = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        plans = online(
            ctx, IntentModel(Settings(_env_file=None, intent_api_key="test"), client), trace
        )
    assert len(plans) == 3 and "error" in trace[0] and len(trace) == 3


def test_m4_partial(ctx, monkeypatch):
    ref = ctx.refs["R1"]
    monkeypatch.setattr("perihelion.motion.inputs.reference", lambda *args: ref)
    c = SimpleNamespace(
        id="X",
        card_uid=ref.uid,
        content_hash="v1",
        action_indices=[3],
        mode="partial",
        document={"actions": [dict(index=3, **ref.actions[3])]},
        query_beat_ids=[["B2"]],
    )
    result = SimpleNamespace(status="ok", top=["X"], decisions=[])
    ctx.refs = ranked(None, SimpleNamespace(candidates=[c]), result)
    assert list(model_input(ctx)["refs"]["R1"]["actions"]) == ["3"]
    with pytest.raises(ValueError, match="局部"):
        compile_plan(ctx, *offline(ctx, 0))
    result.status = "fallback"
    with pytest.raises(ValueError):
        ranked(None, SimpleNamespace(candidates=[c]), result)


def test_keep_valid_boards_after_retries(ctx):
    pairs = [offline(ctx, i) for i in range(3)]
    boards = Options(boards=[b for b, c in pairs])
    batch = Batch(plans=[c for b, c in pairs])
    batch.plans[1].moves[0].targets.reverse()

    def model(system, payload, schema):
        obj = boards if schema is Options else batch
        return SimpleNamespace(content=obj.model_dump_json(), usage={})

    trace = []
    rows = online(ctx, model, trace)
    assert rows[0] and rows[1] is None and rows[2]
    assert trace[-1]["accepted"] == ["A", "C"]
    assert "B案" in trace[-1]["error"] and "实际" in trace[-1]["error"]
