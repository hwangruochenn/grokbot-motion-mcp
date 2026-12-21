import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime import learning, taste


def fixture_project(owner, w):
    root = owner / w
    root.mkdir(parents=True)
    q = "query-" + w
    with closing(sqlite3.connect(root / "director.sqlite3")) as db, db:
        db.execute("CREATE TABLE records(id,kind,body)")
        db.executemany(
            "INSERT INTO records VALUES(?,?,?)",
            [
                (
                    "b",
                    "intents",
                    json.dumps(
                        {
                            "segments": [
                                {
                                    "segment_id": "s",
                                    "text": "看看差别",
                                    "frame": {"discourse_tag": "contrast"},
                                }
                            ]
                        }
                    ),
                ),
                (q, "query", json.dumps({"bundle_id": "b", "segment_id": "s"})),
            ],
        )
    with closing(sqlite3.connect(root / "runtime.sqlite3")) as db, db:
        db.execute("CREATE TABLE v4_state(data)")
        db.execute(
            "INSERT INTO v4_state VALUES(?)",
            (
                json.dumps(
                    {
                        "workflow_id": w,
                        "board": {
                            "shots": [
                                {
                                    "shot_id": "shot1",
                                    "card_refs": [
                                        {"card_uid": "D", "candidate_id": "4", "query_id": q}
                                    ],
                                }
                            ]
                        },
                    }
                ),
            ),
        )
    with closing(sqlite3.connect(owner / "observability.db")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS events(event_id,kind,body)")
        db.execute(
            "INSERT INTO events VALUES(?,?,?)",
            (
                w,
                "retrieval",
                json.dumps(
                    {
                        "workflow_id": w,
                        "payload": {
                            "query_id": q,
                            "segment_id": "s",
                            "candidates": [
                                {"rank": i, "candidate_id": str(i), "card_uid": u}
                                for i, u in enumerate("ABCDE", 1)
                            ],
                        },
                    }
                ),
            ),
        )


def test_contextual_feedback_and_held_out_replay(tmp_path):
    app = FastAPI()
    owner = tmp_path / "a"
    fixture_project(owner, "w1")
    fixture_project(owner, "w2")
    taste.install(
        app, SimpleNamespace(owner=lambda request: tmp_path / request.headers.get("owner", "a"))
    )
    client = TestClient(app, headers={"x-studio": "creator"})
    url = "/v4-taste/vote"
    body = {"event": "w1", "uid": "D", "value": 1, "version": 0}
    assert client.post(url, json=body, headers={"owner": "b"}).status_code == 422
    assert client.post(url, json=dict(body, uid="unknown")).status_code == 422
    assert client.post(url, json=body).is_success
    assert client.post(url, json=body).status_code == 409
    report = client.get("/v4-taste/learning").json()
    assert report["replay"]["samples"] == 0
    assert report["traces"][0]["rows"][3]["shots"] == ["shot1"]
    assert report["traces"][0]["rows"][3]["next"] == 3
    assert not learning.signals(learning.votes(owner), "summary")
    assert client.post(url, json=dict(body, event="w2")).is_success
    assert learning.report(owner, {})["replay"] == {"samples": 2, "before": 0, "after": 2}
    assert client.post(url, json=dict(body, value=0, version=1)).is_success
    assert learning.report(owner, {})["replay"]["samples"] == 0
    assert client.get("/v4-taste/learning", headers={"owner": "b"}).json()["traces"] == []


def test_manual_priority_and_no_repeat_amplification():
    history = {
        i: {"uid": "a", "context": "contrast", "value": v, "workflow": "one", "at": i}
        for i, v in enumerate([1, 1, -1])
    }
    assert learning.signals(history, "contrast") == {"a": -1}
    rows = [{"card_uid": x} for x in "abcde"]
    result = learning.rerank(
        rows,
        {"b": {"state": "trash"}, "a": {"state": "low"}, "e": {"state": "favorite"}},
        {"b": 3, "a": 2, "e": -2},
    )
    assert [x["card_uid"] for x in result] == list("ecda")
    assert rows[0] == {"card_uid": "a"}


def test_relative_steps(monkeypatch):
    monkeypatch.setattr(
        learning,
        "beats",
        lambda k: [{"start": i, "end": i + 2000, "action": str(i)} for i in range(0, 12000, 2000)],
    )
    selection = {"clips": [{"start": 7000, "end": 10000, "facets": ["运动"]}]}
    steps = learning.enrich("card", selection)["clips"][0]["relative_steps"]
    assert steps == [
        {"start": 0, "end": 1000, "action": "6000"},
        {"start": 1000, "end": 3000, "action": "8000"},
    ]
    assert "relative_steps" not in selection["clips"][0]
    assert not taste.suggest("换图使用真实素材，保留所有节奏")


def test_recipes_require_explicit_naming_and_matching_scene(monkeypatch):
    monkeypatch.setattr(learning, "beats", lambda k: [])
    clip = taste.Clip(
        start=200, end=800, facets=["布局"], recipe={"name": "双列展开", "scene": "contrast"}
    ).model_dump()
    saved = {"a": {"clips": [clip]}, "b": {"clips": [dict(clip, recipe=None)]}}
    assert learning.recipes(saved, [{"frame": {"discourse_tag": "steps"}}]) == {}
    segments = [{"frame": {"discourse_tag": "contrast"}}]
    assert [r["source"] for r in learning.recipes(saved, segments)["contrast"]] == ["a"]
    for state in ("low", "trash"):
        saved["a"]["state"] = state
        assert learning.recipes(saved, segments) == {}

def test_vote_memory(tmp_path):
    from perihelion.runtime import choice_memory as memory

    for w in ("first", "second"):
        fixture_project(tmp_path, w)
        learning.record(tmp_path, learning.Vote(event=w, uid="D", value=1, version=0))
    item = memory.panel(tmp_path, {})["experiences"][0]
    assert item["evidence"][0]["candidate"]["rank"] == 4
    decision = memory.Decision(id=item["id"], version=0, op="confirm", rule="先展示差别")
    memory.decide(tmp_path, decision, taste.records)
    assert not memory.recall(tmp_path, [{"frame":{"discourse_tag":"summary"}}])
    assert memory.recall(tmp_path, [{"frame":{"discourse_tag":"contrast"}}])
    learning.record(tmp_path, learning.Vote(event="first", uid="D", value=-1, version=1))
    assert not memory.panel(tmp_path, {})["experiences"][0]["draft"]


def test_independent_intervals(monkeypatch):
    monkeypatch.setattr(learning, "beats", lambda uid: [
        {"start": i, "end": i+1000, "action": "条形逐行增长"} for i in range(0, 3000, 1000)
    ])
    clips = [
        {"start": 0, "end": 3000, "facets": ["运动"], "note": "数据可视化，三个横条对比"},
        {"start": 3000, "end": 4000, "facets": ["视觉"], "note": "原文高亮"},
    ]
    saved = {"a": {"clips": clips}}
    segments = [{"segment_id": "chart", "text": "电池续航从8小时提升到12小时", "frame": {}},
                {"segment_id": "quote", "text": "强调原文关键句", "frame": {}}]
    result = learning.retrieve_clips(saved, segments, limit=1)
    chart, quote = result["chart"][0], result["quote"][0]
    assert len(chart["relative_steps"]) == 3 and chart["start"] == 0
    assert quote["start"] == 3000 and chart["clip_id"] != quote["clip_id"]
    for state in ("low", "trash"):
        saved["a"]["state"] = state
        assert not learning.retrieve_clips(saved, segments)
