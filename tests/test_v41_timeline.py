import hashlib
import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime.studio_host import COOKIE, install
from perihelion.runtime.timeline import replay, stage
from test_v4_a import done, make, ready, send


def test_design_selection_scoped_and_frozen(tmp_path):
    from types import SimpleNamespace
    from perihelion.runtime.design_uses import resolve
    from test_v4_a import plan

    w = make(tmp_path)
    payload = plan(w, 2)
    board = SimpleNamespace(shots=[SimpleNamespace(**s) for s in payload["storyboard"]["shots"]])
    clip = dict(clip_id="clip@2", note="original", facets=["运动"])
    pick = dict(shot_id="0", segment_id="seg", clip_ref="clip@2", borrow=["运动","布局"])
    uses = resolve(board, {"seg":[clip]}, [pick,pick,dict(pick,segment_id="wrong"),
                                         dict(pick,clip_ref="bad"),None])
    assert len(uses) == 1 and uses[0]["borrow"] == ["运动"]
    send(w,"submit_plan",**payload,design_uses=uses)
    clip["note"] = "changed"
    send(w,"approve_plan")
    a,b = w.dispatch()
    assert a.inputs["design_uses"][0]["clip"]["note"] == "original"
    assert "design_uses" not in b.inputs


def test_run_history(tmp_path):
    w = make(tmp_path)
    (task,) = ready(w)
    before = w.snapshot()
    with stage(w, "producer", task, "codex") as emit:
        emit("receipt")
    with pytest.raises(ValueError):
        with stage(w, "render", task):
            raise ValueError("private log line")
    assert w.snapshot() == before
    w.finish(dict(done(task), status="blocked", reason="render.interrupted"))
    send(w, "retry", group_id=task.group_id)
    (retry,) = w.dispatch()
    with stage(w, "source", retry, "restore_render"):
        pass
    w.finish(done(retry))
    with w.store.tx(False) as c:
        report = replay(c, w.scope)
        assert replay(c,w.scope) == report
    assert "private log line" not in json.dumps(report)
    summary = report["summary"]
    assert summary["first_completed"] == 0 and summary["first_total"] == 1
    assert summary["blocked"] == summary["completed"] == 1
    assert summary["producer_receipts"] == summary["reused"] == 1
    assert report["attempts"][0]["stages"][-1]["error_code"] == "ValueError"


def test_legacy_readonly(tmp_path):
    w = make(tmp_path)
    (task,) = ready(w)
    w.finish(done(task))
    with w.store.tx() as c:
        c.execute("DROP TABLE v41_observation_outbox")
    with sqlite3.connect(w.store.db.as_uri()+"?mode=ro",uri=True) as c:
        report = replay(c,w.scope)
    assert report["summary"]["unknown"] == 1
    assert report["summary"]["first_completed"] == 1


def test_owner_isolation(tmp_path):
    app = FastAPI()
    install(app, tmp_path)
    client = TestClient(app, headers={"X-Studio":"creator"})
    key = "a"*32
    token = "b"*64
    root = tmp_path / hashlib.sha256(token.encode()).hexdigest() / key
    root.mkdir(parents=True)
    (root/"brief.json").write_text("{}")
    path = f"/v4/jobs/{key}/timeline"
    assert client.get(path).status_code == 404
    client.cookies.clear()
    client.cookies.set(COOKIE, token)
    res = client.get(path)
    assert res.status_code == 200
    assert res.json()["summary"]["dispatched"] == 0
    assert res.headers["cache-control"] == "no-store"
