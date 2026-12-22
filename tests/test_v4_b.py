import json
import subprocess
from types import SimpleNamespace

import pytest
import test_card_retrieval_search as fixtures
from test_project_m2 import _frame

from perihelion.card_retrieval import RetrievalResults
from perihelion.config import Settings
from perihelion.mcp_server import create_mcp_server
from perihelion.motion.director import Board, Director, Segment, Subtitle, Visual

corpus = fixtures.corpus
retriever = fixtures.retriever


@pytest.fixture
def setup(tmp_path):
    cfg = Settings(
        _env_file=None, db_path=tmp_path / "original.db", studio_media_root=tmp_path, embed_dim=64
    )
    line = Subtitle(
        id="S2",
        text="感知、规划、记忆和工具调用、自我反思。重点看记忆和工具调用。",
        start_ms=0,
        end_ms=6000,
    )
    seg = Segment(
        segment_id="abilities",
        subtitle_ids=["S2"],
        frame=_frame(),
        semantic_hint="介绍五种能力",
        structure_hint="依次聚焦第三和第四项",
        beat_hints=[{"beat_ids": ["enumerate"], "hint": "聚焦"}],
    )

    def hit(uid, channel):
        return {
            "card_uid": uid,
            "content_hash": "v1",
            "score": 0.91,
            "matched_text": "展示",
            "channel": channel,
        }

    hits = RetrievalResults(
        semantic=[hit("a", "semantic")],
        structure=[hit("a", "structure")],
        beats=[
            {
                "query_beat_ids": ["enumerate"],
                "hits": [
                    dict(
                        **hit("b", "beat"),
                        beat_id="L1",
                        action_indices=[1],
                        source_start_sec=11,
                        source_end_sec=12,
                    )
                ],
            }
        ],
    )

    def card(uid, version):
        assert version == "v1"
        return SimpleNamespace(
            card_uid=uid,
            title="演示",
            id=uid,
            start=10,
            end=12,
            duration=2,
            materials=[],
            actions=[
                SimpleNamespace(cue="列举", action="入场", clip_sec=0),
                SimpleNamespace(cue="记忆", action="聚焦", clip_sec=1),
            ],
        )

    reader = SimpleNamespace(
        search_hints=lambda *a, **k: hits, profile_version="local", get_card=card
    )
    d = Director(tmp_path, "p", "w", [line], cfg, retriever=reader, simulated=True)
    return d, seg, hits


def retrieve(d, seg):
    key = d.intents([seg])["bundle_id"]
    return d.search(key, "abilities")


def proposal(q, mode="combine", keys=("C01", "C02")):
    return Visual(
        revision_id="v1",
        style="灰色",
        narrative_goal="讲解",
        continuity_rules=["同组"],
        scenes=[{"scene_id": "scene", "segment_ids": ["abilities"], "goal": "分次聚焦"}],
        decisions=[
            {
                "query_id": q["query_id"],
                "mode": mode,
                "candidate_ids": list(keys),
                "reason": "保留节奏",
            }
        ],
    )


def board(q):
    shots = []
    for name, start, end, quote in [
        ("intro", 0, 3000, "感知"),
        ("third", 3000, 4800, "记忆"),
        ("fourth", 4800, 6000, "工具调用"),
    ]:
        shots.append(
            {
                "shot_id": name,
                "segment_ids": ["abilities"],
                "start_ms": start,
                "end_ms": end,
                "actions": [
                    {
                        "at_ms": start,
                        "action": "展示" + quote,
                        "anchor": {"subtitle_id": "S2", "quote": quote},
                    }
                ],
                "material_slots": [],
                "entry_state": "总览",
                "exit_state": "总览",
                "references": [],
            }
        )
    for shot, c in zip(shots, q["candidates"]):
        shot["references"].append(
            {
                "query_id": q["query_id"],
                "candidate_id": c["candidate_id"],
                "action_indices": c["action_indices"],
            }
        )
    return Board(
        plan_revision_id="v1",
        shots=shots,
        groups=[{"group_id": "g", "shot_ids": [s["shot_id"] for s in shots], "depends_on": []}],
    )


def test_combine_and_resume(setup, tmp_path):
    d, s, _ = setup
    q = retrieve(d, s)
    assert q["simulated"] and q["candidates"][1]["scores"] == {"beat_0": 0.91}
    plan = proposal(q)
    d.visual(q["bundle_id"], plan)
    b = board(q)
    result = d.storyboard(b, save=True)
    assert result["shots"][1]["references"][0]["source_start_ms"] == 11000
    reopened = Director(tmp_path, "p", "w", list(d.lines.values()), d.cfg, simulated=True)
    assert reopened.get("board", "v1") == result
    plan.style = "改动"
    with pytest.raises(ValueError, match="immutable"):
        d.visual(q["bundle_id"], plan)
    b.shots[1].references[0].action_indices = [-1]
    with pytest.raises(ValueError, match="interval"):
        d.storyboard(b)


def test_empty(setup):
    d, s, hits = setup
    hits.semantic.clear()
    hits.structure.clear()
    hits.beats.clear()
    q = retrieve(d, s)
    assert q["status"] == "empty"
    d.visual(q["bundle_id"], proposal(q, "discard", ()))
    assert d.storyboard(board(q))["estimated"]


def test_wrong_quote(setup):
    d, s, _ = setup
    s.frame.progression[0].evidence.quote = "不存在"
    with pytest.raises(ValueError, match="quote"):
        retrieve(d, s)


@pytest.mark.parametrize("index", [-1, 2])
def test_bad_index(setup, index):
    d, s, hits = setup
    hits.beats[0].hits[0].action_indices = [index]
    with pytest.raises(ValueError, match="interval"):
        retrieve(d, s)


async def test_mcp(setup):
    d, s, _ = setup
    d.reader = None
    server = create_mcp_server(d.cfg, director=d)

    async def call(name, **kw):
        result = await server.call_tool(name, kw)
        assert not result.is_error, result.content
        return result.structured_content

    key = (await call("director_intents", segments=[s.model_dump()]))["bundle_id"]
    assert (await call("director_search", bundle_id=key, segment_id="abilities"))[
        "code"
    ] == "index_missing"
    assert (await call("render_group", payload={}))["code"] == "unavailable"
    d.services["project_snapshot"] = lambda p: {"version": 1}
    assert (await call("project_snapshot", payload={}))["version"] == 1
    assert len(await create_mcp_server(d.cfg).list_tools()) == 6


def test_frame(setup, tmp_path):
    d, s, _ = setup
    media = tmp_path / "videos" / "test" / "media"
    media.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=160x90:d=2",
            str(media / "test.mp4"),
        ],
        check=True,
    )
    (tmp_path / "整理").mkdir()
    (tmp_path / "整理" / "选型索引.json").write_text(
        json.dumps(
            {
                "cards": [
                    {
                        "source_author": "b",
                        "card_id": "b",
                        "title": "演示",
                        "preview": "videos/test/media/test.mp4",
                    }
                ]
            }
        ),
        encoding="utf8",
    )
    q = retrieve(d, s)
    assert d.frame(q["query_id"], "C02", 1)["data"].startswith("/9j")
    with pytest.raises(KeyError):
        d.frame(q["query_id"], "C02", 0)


async def test_workflow_handoff(setup, tmp_path):
    from perihelion.observability import Ledger
    from perihelion.preferences import Preferences
    from perihelion.runtime.store import Store
    from perihelion.runtime.workflow_v4 import Workflow

    d, seg, _ = setup
    w = Workflow(Store(tmp_path), "p", "w", "job")
    w.command(
        {
            "schema": "command.v1",
            "project_id": "p",
            "workflow_id": "w",
            "op": "start",
            "command_id": "start",
            "expected_version": 0,
            "target_revision_id": "draft",
        },
        actor="user",
    )
    d = Director(
        tmp_path,
        "p",
        "w",
        list(d.lines.values()),
        d.cfg,
        workflow=w,
        retriever=d.reader,
        preferences=Preferences(Ledger(tmp_path / "memory.db")),
    )
    server = create_mcp_server(d.cfg, director=d)

    async def call(name, **args):
        result = await server.call_tool(name, args)
        assert not result.is_error, result.content
        return result.structured_content

    assert (await call("recall_preferences", payload={}))["effective"] == {}
    key = (await call("director_intents", segments=[seg.model_dump()]))["bundle_id"]
    q = await call("director_search", bundle_id=key, segment_id="abilities")
    await call("director_visual", bundle_id=key, plan=proposal(q).model_dump())
    payload = board(q).model_dump(exclude_defaults=True)
    assert "action_targets" not in payload["shots"][0]
    assert Board.model_validate(payload).shots[0].action_targets == []
    payload["shots"][0]["action_targets"] = ["timing", "color"]
    await call("director_storyboard", board=payload, save=True)
    args = {
        "revision_id": "v1",
        "command_id": "proposal",
        "expected_version": 1,
        "target_revision_id": "draft",
    }
    response = await call("director_submit", **args)
    assert response["state"] == "awaiting_plan"
    assert await call("director_submit", **args) == response
    assert w.snapshot()["plan"]["style"]["simulated"]
    assert (await call("project_task", payload={"op": "approve_plan"}))["code"] == "forbidden"
    assert w.snapshot()["state"] == "awaiting_plan"

    from test_v4_a import send

    from perihelion.runtime import memory

    send(w, "approve_plan")
    task, = w.dispatch()
    shot = task.inputs["shots"][0]
    assert shot["action_targets"] == ["timing", "color"]
    rules = [{"id": "c", "scope": "pattern", "selector": "color", "target": "color", "desired": "暖色"}]
    contexts = memory.shot_context(rules, w.snapshot(), task)
    assert contexts[shot["shot_id"]]["effective"][0]["id"] == "c"


def test_wrong_source_and_cycle(setup):
    d, s, _ = setup
    q = retrieve(d, s)
    with pytest.raises(KeyError):
        d.visual(q["bundle_id"], proposal(dict(q, query_id="invented")))
    d.visual(q["bundle_id"], proposal(q))
    b = board(q)
    b.groups[0].depends_on = ["g"]
    with pytest.raises(ValueError):
        d.storyboard(b)
    b = board(q)
    b.shots[0].actions[0].anchor.quote = "invented"
    with pytest.raises(ValueError, match="quote"):
        d.storyboard(b)


def test_qwen_same_contract(setup):
    from perihelion.projects.intent import IntentRun

    d, s, _ = setup
    run = IntentRun(
        project_id="p",
        source_revision=1,
        audio_sha256="a" * 64,
        model="qwen-plus",
        prompt_version="test",
        segmentation_degraded=False,
        attempts=[],
        segments=[
            {
                "frame": s.frame,
                "subtitles": list(d.lines.values()),
                "boundary_reason": "test",
                "route_query": {"asr_text": "ignored", "duration_sec": 6.0},
                "retrieval_hints": s.model_dump(exclude={"frame", "segment_id", "subtitle_ids"}),
            }
        ],
    )
    a = d.intents([s])["segments"][0]
    b = d.from_run(run, ["abilities"])["segments"][0]
    assert b == {**a, "model": "qwen-plus"}


def test_c_grants():
    from perihelion.motion.director import production_ports

    workspace = SimpleNamespace(render=lambda **kwargs: kwargs)
    authority = SimpleNamespace(
        group=lambda key: (workspace, {"task": {"attempt_id": key}, "project_id": "trusted"})
    )
    assert production_ports(authority)["render_group"](
        {"attempt_id": "a", "root": "other", "grant": {}}
    ) == {"task": {"attempt_id": "a"}, "project_id": "trusted"}


def test_real_sqlite_channels(setup, retriever, tmp_path):
    d, s, _ = setup
    d = Director(
        tmp_path,
        "p",
        "w",
        list(d.lines.values()),
        retriever.settings,
        retriever=retriever,
        simulated=True,
    )
    s.semantic_hint = "compare"
    s.structure_hint = "merge"
    s.beat_hints[0].hint = "focus"
    q = retrieve(d, s)
    assert q["candidates"][0]["scores"] == {"semantic": 1, "structure": 1}
    local = next(c for c in q["candidates"] if c["beat_id"] == "L1")
    assert local["action_indices"] == [1] and local["source_start_ms"] == 18000
    d.visual(q["bundle_id"], proposal(q, "partial", [local["candidate_id"]]))
    b = board({**q, "candidates": [local]})
    d.storyboard(b, save=True)
    assert d.payload("v1")["storyboard"]["shots"][0]["card_refs"][0]["card_uid"] == "A"

def test_studio_creative_freedom(setup):
    d, segment, _ = setup
    q = retrieve(d, segment)
    plan = proposal(q)
    plan.decisions.clear()
    d.visual(q["bundle_id"], plan, creative=True)
    b = board(q)
    b.shots[0].actions[0].anchor.quote = "paraphrased"
    b.shots[0].references.clear()
    b.shots[1].references[0].action_indices = [999, 999]
    result = d.storyboard(b, creative=True)
    assert result["shots"][1]["references"][0]["action_indices"] == q["candidates"][1]["action_indices"]
    b.shots[1].start_ms += 10
    with pytest.raises(ValueError, match="gap"):
        d.storyboard(b, creative=True)
