import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from test_v4_a import done, make, plan, send

from perihelion.runtime.reviews import Review, decorate_reviews, save_review
from perihelion.runtime.store import uid
from perihelion.runtime.studio_host import COOKIE, install
from perihelion.runtime.timeline import replay


def produce(w):
    use = {"use_id": "ref", "shot_id": "0", "clip_ref": "clip@2"}
    send(w, "submit_plan", **plan(w), design_uses=[use])
    send(w, "approve_plan")
    task, = w.dispatch()
    report = [None, {"use_id": []}, {"use_id": "wrong", "status": "used"},
              {"use_id": "ref", "status": "partial", "group_ms": [10, 70]},
              {"use_id": "ref", "status": "used"}]
    w.finish(done(task), design_report=report)
    return {"attempt_id": task.attempt_id, "shot_id": "0", "group_id": "0", "review_id": uid()}


def test_claim_review_separate(tmp_path):
    w = make(tmp_path)
    target = produce(w)
    state = w.snapshot()
    def stats():
        with w.store.tx(False) as c:
            return replay(c, w.scope)["summary"]["reviews"]
    assert stats() == {"shots": 0, "planned": 1, "claimed": 1, "confirmed": 0, "rejected": 0, "unknown": 1}
    body = Review(**target, use_id="ref", adoption="no", note="private", group_ms=[0, 90])
    first = save_review(w, body)
    assert save_review(w, body) == first
    assert first["clip_ref"] == "clip@2" and first["artifact_id"] == "preview"
    assert stats()["rejected"] == 1
    with pytest.raises(HTTPException, match="409"):
        save_review(w, body.model_copy(update={"verdict":"like"}))
    def vote(_):
        try:
            save_review(w, body.model_copy(update={"previous_id": body.review_id,
                                                       "review_id": uid(), "adoption": "yes"}))
            return 200
        except HTTPException as exc:
            return exc.status_code
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(vote, range(2))) == [200, 409]
    assert stats()["confirmed"] == 1 and not stats()["rejected"]
    shots = [{"shot_id": "0", "design_uses": state["design_uses"]}]
    decorate_reviews(w, state, [{"group_id": "0", "motion_shots": shots}])
    use = shots[0]["design_uses"][0]
    assert use["claim"]["status"] == "partial" and use["review"]["adoption"] == "yes"
    assert w.snapshot() == state


@pytest.mark.parametrize("update,code", [
    ({"attempt_id": "old"},409), ({"shot_id": "other"},422),
    ({"group_ms": [99,101]},422), ({"use_id": "foreign"},422), ({"adoption": "yes"},422)])
def test_invalid_target(tmp_path, update, code):
    w = make(tmp_path)
    with pytest.raises(HTTPException) as err:
        save_review(w, Review(**(produce(w) | update)))
    assert err.value.status_code == code


def test_owner_bound_http(tmp_path, monkeypatch):
    app = FastAPI()
    install(app, tmp_path)
    client = TestClient(app, headers={"X-Studio":"creator"})
    key, token = "a"*32, "b"*64
    root = tmp_path / hashlib.sha256(token.encode()).hexdigest() / key
    root.mkdir(parents=True)
    (root/"brief.json").write_text("{}")
    url = f"/v4/jobs/{key}/"
    client.cookies.set(COOKIE, token)
    assert client.get(url+"timeline").status_code == 200
    from perihelion.runtime.scheduler import Workflow
    from perihelion.runtime.store import Store
    w = Workflow(Store(root), key, key, key, verify=lambda _: True)
    import test_v4_a
    original = test_v4_a.cmd
    def scoped(workflow, op, **kwargs):
        return dict(original(workflow, op, **kwargs), project_id=key, workflow_id=key)
    monkeypatch.setattr(test_v4_a, "cmd", scoped)
    payload = produce(w) | {"verdict": "like", "note": "private"}
    response = client.post(url+"reviews", json=payload)
    assert response.status_code == 200, response.text
    report = client.get(url+"timeline")
    assert "private" not in report.text
    assert report.json()["summary"]["reviews"]["shots"] == 1
    client.cookies.clear()
    assert client.post(url+"reviews", json=payload).status_code == 404


def test_refill_while_first_group_busy(tmp_path, monkeypatch):
    from threading import Event

    from perihelion.runtime import studio_engine as engine

    w = make(tmp_path)
    payload = plan(w, 3)
    payload["storyboard"]["groups"][2]["depends_on"] = ["1"]
    send(w, "submit_plan", **payload)
    send(w, "approve_plan")
    signal = Event()
    order = []

    def worker(w, root, task, prefs, model):
        if task.group_id == "0":
            assert signal.wait(5), "group 2 was delayed behind an unrelated task"
        if task.group_id == "2":
            assert w.snapshot()["groups"]["1"]["status"] == "completed"
        w.finish(done(task))
        order.append(task.group_id)
        if task.group_id == "2":
            signal.set()

    monkeypatch.setattr(engine, "render", worker)
    monkeypatch.setattr(engine, "compose", lambda *_: order.append("cut"))
    engine.advance(w, tmp_path, {}, [], None)
    assert order == ["1", "2", "0", "cut"]
