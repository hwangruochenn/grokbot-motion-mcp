import json
from pathlib import Path

import httpx

from perihelion.config import Settings
from perihelion.projects.alignment import Subtitle, read_script
from perihelion.projects.assets import Asset
from perihelion.projects.intent import IntentFrame, Segmentation
from perihelion.projects.intent_analysis import (
    IntentModel,
    ModelReply,
    analyze_project,
    revise_intent,
)
from perihelion.projects.workflow import ProjectStore


def _project(store):
    audio = Asset(
        sha256="a" * 64,
        path="media/test.wav",
        original_name="test.wav",
        kind="audio",
        duration_ms=9000,
        has_audio=True,
    )
    lines = ["Agent有三个模块。", "它们是规划、记忆和工具调用。", "下面先讲记忆。"]
    project = store.create(audio, read_script("\n".join(lines)), [])
    return store._update(
        project,
        "test_fixture",
        confirmed=True,
        visuals=[],
        subtitles=[
            Subtitle(id=f"S{i + 1}", text=line, start_ms=i * 3000, end_ms=(i + 1) * 3000)
            for i, line in enumerate(lines)
        ],
    )


def _frame(focus=None):
    return {
        "purpose": ["explain"],
        "discourse_tag": "composition",
        "entities": [
            {
                "id": "memory",
                "name": "记忆",
                "evidence": {
                    "subtitle_id": "S2",
                    "quote": "记忆",
                },
            }
        ],
        "groups": [],
        "relations": [],
        "progression": [
            {
                "id": "enumerate",
                "description": "介绍三个成员",
                "relation_ids": [],
                "type": "enumerate",
                "targets": ["memory"],
                "before_count": None,
                "after_count": 3,
                "evidence": {"subtitle_id": "S2", "quote": "规划、记忆和工具调用"},
            }
        ],
        "outcome": None,
        "next_focus": focus,
        "ambiguities": [],
        "visual_requirements": [{"beat_id": "enumerate", "text": "呈现三个同级成员"}],
    }


def test_two_stage_analysis_repairs_bad_evidence_and_persists_against_source_revision(tmp_path):
    store = ProjectStore(tmp_path)
    project = _project(store)
    calls = []

    def reply(prompt, payload, schema):
        calls.append((schema, payload))
        if schema is Segmentation:
            return ModelReply(
                json.dumps(
                    {
                        "global_context": {
                            "topic": "Agent组成",
                            "summary": "列举后讲解记忆",
                            "entities": _frame()["entities"],
                            "groups": [],
                        },
                        "boundaries": [
                            {"end_id": "S2", "reason": "列举"},
                            {"end_id": "S3", "reason": "聚焦"},
                        ],
                    }
                )
            )
        if payload["current"][0]["id"] == "S3":
            return ModelReply("{}")
        quote = "下面先讲记忆" if "repair" in payload else "下面先讲规划"
        return ModelReply(
            json.dumps(
                _frame(
                    {
                        "entity_id": "memory",
                        "evidence": {"subtitle_id": "S3", "quote": quote},
                    }
                )
            )
        )

    run = analyze_project(project, model_name="fixture", complete=reply)
    assert run.segments[0].frame.next_focus.entity_id == "memory"
    assert run.segments[0].route_query.duration_sec == 6
    assert run.segments[0].route_query.discourse_tag == "composition"
    assert calls[2][1]["repair"]["error"].startswith("quote does not match")
    assert run.segments[1].degraded
    assert run.segments[1].route_query.asr_text == "下面先讲记忆。"
    assert run.segments[1].route_query.discourse_hint == ""
    run_id = store.save_intent(run)
    assert store.load_intent() == (run_id, run)
    reviewed = revise_intent(run_id, run, 1, IntentFrame.model_validate(_frame()))
    assert reviewed.parent_run_id == run_id
    assert reviewed.segments[0].frame.next_focus is None
    assert run.segments[0].frame.next_focus.entity_id == "memory"
    assert store.load().revision == project.revision


def test_repeated_bad_segmentation_falls_back_with_full_coverage(tmp_path):
    project = _project(ProjectStore(tmp_path))
    run = analyze_project(
        project,
        model_name="fixture",
        complete=lambda *_: ModelReply('{"boundaries":[{"end_id":"S1","reason":"example"}]}'),
    )
    assert run.segmentation_degraded
    assert len(run.attempts) == 2
    assert run.segments[0].subtitles == project.subtitles


def test_model_uses_structured_response():
    def response(request):
        data = json.loads(request.content)
        assert data["enable_thinking"] is False
        assert data["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"total_tokens": 10},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        model = IntentModel(
            Settings(_env_file=None, db_path=Path("ignored"), embed_api_key="test"), client
        )
        assert model("segment", {}, Segmentation).usage == {"total_tokens": 10}


def test_global_ids_survive_distant_reference_and_concurrent_segment_isolation(tmp_path):
    from threading import Barrier

    from perihelion.projects.alignment import TimeRange
    from perihelion.projects.workflow import Visual

    store = ProjectStore(tmp_path)
    original = _project(store)
    lines = [
        "规划和记忆。",
        "先讲规划。",
        "出门旅行。",
        "先选城市。",
        "然后买票。",
        "安排行程。",
        "第二个负责记录。",
    ]
    subtitles = [
        Subtitle(id=f"S{i}", text=line, start_ms=(i - 1) * 1000, end_ms=i * 1000)
        for i, line in enumerate(lines, 1)
    ]
    lock = Visual(
        kind="empty",
        timeline=TimeRange(start_ms=6000, end_ms=7000),
        asset=None,
        source=None,
        color=None,
        locked=True,
    )
    project = store._update(original, "fixture", subtitles=subtitles, visuals=[lock])
    info = {
        "topic": "模块",
        "summary": "介绍后依次讲解",
        "entities": [
            {"id": name, "name": name, "evidence": {"subtitle_id": "S1", "quote": name}}
            for name in ("规划", "记忆")
        ],
        "groups": [
            {
                "id": "G1",
                "members": ["规划", "记忆"],
                "declared_count": 2,
                "evidence": {"subtitle_id": "S1", "quote": lines[0]},
            }
        ],
    }
    plan = {
        "global_context": info,
        "boundaries": [{"end_id": f"S{i}", "reason": "说明"} for i in (1, 2, 6, 7)],
    }
    barrier = Barrier(4)

    def reply(prompt, payload, schema):
        if schema is Segmentation:
            assert set(payload) == {"subtitles", "locked_visuals"}
            return ModelReply(json.dumps(plan))
        assert "repair" not in payload
        barrier.wait(timeout=5)
        cue = payload["current"][0]
        assert bool(payload["locked_visuals"]) == (cue["id"] == "S7")
        assert payload["global_context"] == info
        if cue["id"] == "S7":
            assert [x["id"] for x in payload["before"]] == ["S3", "S4", "S5", "S6"]
            assert not payload["after"]
        evidence = {"subtitle_id": cue["id"], "quote": cue["text"]}
        frame = _frame()
        frame["entities"] = []
        frame["progression"][0].update(
            type="focus",
            evidence=evidence,
            targets=["记忆" if cue["id"] == "S7" else "规划"],
            after_count=None,
        )
        return ModelReply(json.dumps(frame))

    run = analyze_project(project, model_name="mock", complete=reply, max_workers=4)
    assert [a.segment_number for a in run.attempts] == [None, 1, 2, 3, 4]
    assert all(a.prompt_digest and not a.error for a in run.attempts)
    assert run.attempts[-1].input_refs["entities"] == ["规划", "记忆"]
    assert run.segments[-1].frame.progression[0].targets == ["记忆"]
    run_id = store.save_intent(run)
    assert store.load_intent() == (run_id, run)


def test_rewrite_repair_and_revision(tmp_path):
    from perihelion.projects.intent import RetrievalHints
    from perihelion.projects.intent_analysis import response_schema

    store = ProjectStore(tmp_path)
    project = _project(store)
    info = {
        "topic": "模块",
        "summary": "列举后展开",
        "entities": _frame()["entities"],
        "groups": [],
    }

    def reply(prompt, payload, schema):
        if schema is Segmentation:
            return ModelReply(
                json.dumps(
                    {"global_context": info, "boundaries": [{"end_id": "S3", "reason": "组成"}]}
                )
            )
        if schema is IntentFrame:
            frame = _frame()
            frame["entities"] = []
            frame["progression"].append(
                {
                    "id": "focus",
                    "type": "focus",
                    "targets": ["memory"],
                    "relation_ids": [],
                    "description": "进入第二项",
                    "before_count": None,
                    "after_count": None,
                    "evidence": {"subtitle_id": "S3", "quote": "记忆"},
                }
            )
            return ModelReply(json.dumps(frame))
        assert schema is RetrievalHints
        assert set(response_schema(schema)["required"]) == {
            "semantic_hint",
            "structure_hint",
            "beat_hints",
        }
        assert payload["global_context"]["entities"] == info["entities"]
        assert "semantic_hint" not in payload["intent_frame"]
        ids = ["enumerate", "focus"] if "repair" in payload else ["B9"]
        return ModelReply(
            json.dumps(
                {
                    "semantic_hint": "介绍整体",
                    "structure_hint": "三项聚焦第二项",
                    "beat_hints": [{"beat_ids": ids, "hint": "列举后聚焦"}],
                }
            )
        )

    run = analyze_project(project, model_name="fixture", complete=reply, rewrite=True)
    assert [a.stage for a in run.attempts] == ["segment", "extract", "rewrite", "rewrite"]
    assert "B9" in run.attempts[-2].error
    segment = run.segments[0]
    assert segment.retrieval_source == "model"
    assert segment.route_query.discourse_hint == "介绍整体"
    assert segment.retrieval_hints.beat_hints[0].beat_ids == ["enumerate", "focus"]
    run_id = store.save_intent(run)
    assert store.load_intent() == (run_id, run)
    revised = revise_intent(run_id, run, 1, segment.frame)
    assert revised.segments[0].retrieval_hints is None
    assert revised.segments[0].route_query.discourse_hint == ""


def test_rewrite_fallback_preserves_frame(tmp_path):
    project = _project(ProjectStore(tmp_path))
    plan = Segmentation.model_validate({"boundaries": [{"end_id": "S3", "reason": "组成"}]})

    def reply(prompt, payload, schema):
        if schema is IntentFrame:
            return ModelReply(json.dumps(_frame()))
        return ModelReply('{"semantic_hint":" ","structure_hint":"a","beat_hints":[]}')

    run = analyze_project(
        project, model_name="fixture", complete=reply, boundaries=plan, rewrite=True
    )
    segment = run.segments[0]
    assert not segment.degraded
    assert segment.retrieval_source == "frame"
    assert segment.route_query.discourse_hint == segment.frame.progression[0].description
    assert len(run.attempts) == 3
    failed = analyze_project(
        project,
        model_name="fixture",
        complete=lambda *_: ModelReply("{}"),
        boundaries=plan,
        rewrite=True,
    )
    assert failed.segments[0].retrieval_source == "asr"
    assert all(a.stage == "extract" for a in failed.attempts)
