import subprocess
from types import SimpleNamespace

import pytest
from test_v4_a import done, make, ready, send

from perihelion.runtime import repair, studio_engine, work_queue
from perihelion.runtime.timeline import replay
from perihelion.runtime.workflow_v4 import Rejected


class Prefs:
    def recall(self, *args, **kwargs):
        return {"effective": {}}


BAD = "tl.to(el,{opacity:1);"
FIX = {"before": "opacity:1)", "after": "opacity:1})"}


@pytest.mark.parametrize("auto", [True, False])
def test_repair_path(tmp_path, monkeypatch, auto):
    w = make(tmp_path)
    first, = ready(w)
    if auto:
        send(w, "repair_policy", enabled=True)
    calls = []
    scenes = []

    def model(worker, folder, role, prompt, task):
        calls.append(role)
        if role == "producer":
            return {"html": "hello", "css": "body{}", "js": BAD}
        assert prompt["js"] == BAD and "rules" not in prompt
        return FIX

    def render(root, task, scene, **kwargs):
        scenes.append(scene)
        if scene["js"] == BAD:
            raise subprocess.CalledProcessError(1, "node")
        return done(task)

    monkeypatch.setattr("perihelion.render.freeform.render_scene", render)
    monkeypatch.setattr(studio_engine, "compose", lambda *_: None)
    studio_engine.advance(w, tmp_path, {}, [], Prefs(), model)
    if not auto:
        assert calls == ["producer"]
        assert w.snapshot()["groups"]["0"]["diagnosis"]["code"] == "js_syntax"
        with pytest.raises(Rejected):
            send(w, "repair_once", group_id="0", attempt_id="stale")
        send(w, "repair_once", group_id="0", attempt_id=first.attempt_id)
        studio_engine.advance(w, tmp_path, {}, [], Prefs(), model)
    assert calls == ["producer", "repair"]
    assert scenes[1] == dict(scenes[0], js="tl.to(el,{opacity:1});")
    assert work_queue.saved_source(w, first.attempt_id)["js"] == BAD
    group = w.snapshot()["groups"]["0"]
    assert group["status"] == "completed" and group["tries"] == 2
    assert not w.snapshot().get("auto_repair")
    with w.store.tx(False) as c:
        report = replay(c, w.scope)
    assert report["summary"]["repaired"] == report["summary"]["repairs"] == 1
    assert report["attempts"][1]["repair"]["automatic"] is auto


@pytest.mark.parametrize("patch", [{}, {"before":"1","after":"2"},
                                   {"before":"1","after":"1"}, {"before":"1","after":"1;"},
                                   dict(FIX, html="changed")])
def test_no_unbounded_changes(patch):
    with pytest.raises(repair.RepairStopped):
        repair.apply_patch(BAD, patch, 1)


def test_interrupt_and_generic_failure(tmp_path):
    t = SimpleNamespace(attempt_id="x")
    path = tmp_path/"x"
    path.mkdir()
    reason = "render.CalledProcessError"
    assert repair.diagnose(tmp_path,t,reason,{"js": "alert('a')"},"ctx")["action"] == "wait_user"
    for log, code in [("render_cancelled_by_sigint","interrupted"),("ENOSPC","disk_full"),
                      ("file ENOENT","missing_file"),("EAGAIN","temporary")]:
        (path/"render.log").write_text(log)
        d = repair.diagnose(tmp_path,t,reason,{"js": BAD},"ctx")
        assert d["code"] == code and d["action"] != "repair_source"


def test_one_reservation_and_no_loop(tmp_path):
    w = make(tmp_path)
    w.limit = 4
    a,b = ready(w, 2)
    send(w, "repair_policy", enabled=True)
    def fail(t):
        d = repair.diagnose(tmp_path,t,"render.CalledProcessError",{"js": BAD},"ctx")
        w.finish(dict(done(t),status="blocked",reason="render.CalledProcessError"), diagnosis=d)
    fail(a)
    fail(b)
    t, = w.dispatch()
    assert t.group_id == a.group_id
    send(w, "repair_policy", enabled=True)
    fail(t)
    assert not w.dispatch()
    assert w.snapshot()["groups"]["0"]["diagnosis"]["action"] == "stop"
    with pytest.raises(Rejected):
        send(w, "repair_once", group_id="0",attempt_id=t.attempt_id)


def test_changed_inputs_block_model_and_retry(tmp_path, monkeypatch):
    w = make(tmp_path)
    task, = ready(w)
    worker = work_queue.claim(w, task)
    work_queue.save_source(worker, task, b'{"html":"test","css":"","js":"tl.to(el,{opacity:1);"}')
    reason = "render.CalledProcessError"
    d = repair.diagnose(tmp_path, task, reason, {"js": BAD}, "changed-context")
    worker.finish(dict(done(task), status="blocked", reason=reason), diagnosis=d)
    send(w, "repair_once", group_id="0", attempt_id=task.attempt_id)
    studio_engine.advance(w, tmp_path, {}, [], Prefs(), lambda *_: pytest.fail("model called"))
    group = w.snapshot()["groups"]["0"]
    assert group["diagnosis"]["action"] == "stop"
    with pytest.raises(Rejected):
        send(w, "retry", group_id="0")
