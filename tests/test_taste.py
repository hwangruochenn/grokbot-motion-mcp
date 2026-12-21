from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime import taste


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        taste,
        "sources",
        lambda owner, media=True: [{"id": k, "start": 1000, "end": 12000} for k in ("a", "b")],
    )
    app = FastAPI()
    taste.install(app, SimpleNamespace(owner=lambda r: tmp_path / r.headers.get("owner", "one")))
    return TestClient(app, headers={"X-Studio": "creator"})


def test_selection(client):
    path = "/v4-taste/edit"
    clip = {"start": 7000, "end": 10000, "facets": ["运动"], "note": "保留轻微回弹"}
    assert client.post(path, json={"versions": {"a": 0}, "clips": [clip]}).status_code == 200
    assert (
        client.post(path, json={"versions": {"b": 0, "a": 0}, "state": "trash"}).status_code == 409
    )
    assert client.get("/v4-taste/data", headers={"owner": "two"}).json()["entries"] == {}
    assert (
        client.post(path, json={"versions": {"a": 1, "b": 0}, "state": "trash"}).status_code == 200
    )
    restored = client.post(path, json={"versions": {"a": 2, "b": 1}, "undo": True}).json()
    saved, = restored["a"]["clips"]
    assert saved == dict(clip, clip_uid=saved["clip_uid"], clip_version=1)
    assert "state" not in restored["b"]
    for start, end in [(900, 1100), (2000, 13000), (8000, 8000)]:
        assert (
            client.post(
                path, json={"versions": {"a": 3}, "clips": [dict(clip, start=start, end=end)]}
            ).status_code
            == 422
        )
    assert client.get("/v4-taste/data", headers={"X-Studio": "wrong"}).status_code == 403
    assert "局部精选" in client.get("/v4-taste").text


def test_clip_identity(client):
    def edit(version, **kw):
        return client.post("/v4-taste/edit", json={"versions":{"a":version}, **kw})

    c = {"start": 1400,"end": 2000,"facets": ["运动"],"note": "a"}
    a,b = edit(0, clips=[c,dict(c,note="b")]).json()["a"]["clips"]
    assert a["clip_uid"] != b["clip_uid"]
    assert edit(1,clips=[b,a]).json()["a"]["clips"] == [b,a]
    changed = edit(2,clips=[b,dict(a,end=2150)]).json()["a"]["clips"]
    assert changed == [b,dict(a,end=2150,clip_version=2)]
    assert edit(3,clips=[a]).status_code == 409
    assert edit(3,undo=True).json()["a"]["clips"] == [b,dict(a,clip_version=3)]


def test_own_clip_retrievable():
    from perihelion.runtime.clip_search import documents
    c = {"start": 7000,"end": 10000,"facets": ["运动"],"note": "限制条件",
             "clip_uid": "a"*32,"clip_version": 2}
    doc, = documents({"own/example":{"clips":[c]}})
    assert doc[0]["clip_id"] == "a"*32+"@2"


def test_order():
    rows = [{"card_uid": k} for k in "abcde"]
    selected = {"a": {"state": "low"}, "c": {"state": "favorite"}, "d": {"state": "trash"}}
    assert [r["card_uid"] for r in taste.order(rows, selected)] == list("cbea")


def test_review(client, tmp_path):
    from perihelion.observability.v4 import receive

    owner = tmp_path / "one"
    owner.mkdir()
    ledger = taste.Ledger(owner / "observability.db")
    prefs = taste.Preferences(ledger)
    text = "先让人看清背景再变暗"
    receive(
        ledger,
        "runtime",
        {
            "schema": "event.v1",
            "seq": 1,
            "event_id": "e1",
            "at": "2026-12-17T01:00:00Z",
            "project_id": "p",
            "workflow_id": "w",
            "job_id": "j",
            "run_id": "r",
            "actor": "user",
            "type": "edit_recorded",
            "revision_id": "v1",
            "payload": {"instruction": text},
        },
    )
    event = client.get("/v4-taste/data").json()["events"][0]
    assert event["suggestion"] and not taste.suggest("按分镜替换素材")
    url = "/v4-taste/memory"
    body = {
        "op": "propose",
        "workflow": "w",
        "event": event["id"],
        "scope": "pattern",
        "pattern": "entry",
        "rule": event["suggestion"],
    }
    assert client.post(url, json=body, headers={"owner": "two"}).status_code == 422
    p = client.post(url, json=body).json()
    assert p["status"] == "candidate" and not prefs.recall("p", pattern_id="entry")["effective"]
    for op in ("confirm", "pause"):
        p = client.post(
            url, json={"op": op, "version": p["version"], "id": p["preference_id"]}
        ).json()
        assert bool(prefs.recall("p", pattern_id="entry")["effective"]) == (op == "confirm")
        assert not prefs.recall("p", pattern_id="layout")["effective"]

def test_choice_memory(client, tmp_path):
    from perihelion.runtime import choice_memory

    url = "/v4-taste/choices"
    clip = {"start": 7000, "end": 10000, "facets": ["运动"], "note": "轻微回弹"}
    for k in "ab":
        assert client.post("/v4-taste/edit", json={"versions": {k: 0}, "clips": [clip, clip]}).is_success
        panel = client.get(url).json()
        assert len(panel["experiences"]) == int(k == "b")
    assert len(panel["recent"]) == 2
    assert not choice_memory.recall(tmp_path / "one", [])
    body = {"id": panel["experiences"][0]["id"], "version": 0, "op": "confirm", "rule": "保留轻微回弹"}
    assert client.post(url, json=body).is_success
    assert client.post(url, json=body).status_code == 409
    assert choice_memory.recall(tmp_path / "one", []) == [{"scene": "*", "rule": body["rule"]}]
    assert not client.get(url, headers={"owner":"two"}).json()["principles"]
    for version, op in enumerate(["pause", "resume", "delete"], 1):
        assert client.post(url, json=dict(body, op=op, version=version)).is_success
        assert bool(choice_memory.recall(tmp_path / "one", [])) == (op == "resume")
    assert client.post("/v4-taste/edit", json={"versions":{"a":1},"undo":True}).is_success
    assert client.post(url, json=body).status_code == 409
    assert not client.get(url).json()["experiences"]
