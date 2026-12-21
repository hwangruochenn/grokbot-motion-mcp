from test_v4_a import done, plan, send

from perihelion.runtime.store import Store
from perihelion.runtime.workflow_v4 import Workflow


def test_three_parallel_slots_refill_after_failure(tmp_path):
    w = Workflow(Store(tmp_path), "p", "w", "j", verify=lambda _: True)
    assert w.capacity == 3
    send(w, "submit_plan", **plan(w, 5))
    send(w, "approve_plan")
    a, b, c = w.dispatch()
    assert {a.group_id, b.group_id, c.group_id} == {"0", "1", "2"}
    assert not w.dispatch()
    w.finish(dict(done(b), status="blocked", reason="render.timeout"))
    (d,) = w.dispatch()
    assert d.group_id == "3"
    assert w.snapshot()["groups"]["0"]["status"] == "running"
    assert w.snapshot()["groups"]["1"]["status"] == "blocked"
    assert w.snapshot()["groups"]["2"]["status"] == "running"


def test_parallelize_approved_serial_plan_preserves_attempt_and_artifacts(tmp_path):
    w = Workflow(Store(tmp_path), "p", "w", "j", verify=lambda _: True)
    payload = plan(w, 5)
    for i, g in enumerate(payload["storyboard"]["groups"]):
        g["depends_on"] = [str(i-1)] if i else []
    send(w, "submit_plan", **payload)
    send(w, "approve_plan")
    (a,) = w.dispatch()
    w.finish(done(a))
    (b,) = w.dispatch()
    before = w.snapshot()
    send(w, "parallelize")
    after = w.snapshot()
    assert after["board"] == before["board"]
    assert after["revision_id"] == before["revision_id"]
    assert after["groups"]["0"]["result"] == before["groups"]["0"]["result"]
    assert after["groups"]["1"]["task"] == before["groups"]["1"]["task"]
    assert all(not g["depends_on"] for g in after["groups"].values())
    c, d = w.dispatch()
    assert {c.group_id, d.group_id} == {"2", "3"}
    assert not w.dispatch()
    assert w.finish(done(b))
    (e,) = w.dispatch()
    assert e.group_id == "4"
    assert any(event["type"] == "parallelize" for event in w.events())


def test_three_workers_actually_run_together(tmp_path, monkeypatch):
    from threading import Barrier

    from perihelion.runtime import studio_engine

    w = Workflow(Store(tmp_path), "p", "w", "j", verify=lambda _: True)
    send(w, "submit_plan", **plan(w, 3))
    send(w, "approve_plan")
    started = Barrier(3, timeout=8)

    def render(w, root, task, prefs, model):
        started.wait()
        w.finish(done(task))

    monkeypatch.setattr(studio_engine, "render", render)
    monkeypatch.setattr(studio_engine, "compose", lambda *_: None)
    studio_engine.advance(w, tmp_path, {}, [], None)
    assert w.snapshot()["state"] == "composing"
    assert all(g["status"] == "completed" for g in w.snapshot()["groups"].values())
