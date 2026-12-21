import pytest

from perihelion.runtime.scheduler import Workflow
from perihelion.runtime.session import AppSession, MockSession
from perihelion.runtime.store import Store, uid
from perihelion.runtime.workflow_v4 import QuotaExceeded, Rejected


def make(tmp_path):
    return Workflow(Store(tmp_path), "p", "w", "j", verify=lambda evidence: True, max_attempts=2, capacity=2)


def cmd(w, op, **payload):
    s = w.snapshot()
    return {
        "schema": "command.v1",
        "project_id": "p",
        "workflow_id": "w",
        "command_id": uid(),
        "op": op,
        "expected_version": s["version"],
        "target_revision_id": s["revision_id"],
        "payload": payload,
    }


def send(w, op, **payload):
    return w.command(
        cmd(w, op, **payload),
        actor={"submit_plan": "director", "submit_cut": "composer", "export": "exporter"}.get(
            op, "user"
        ),
    )


def plan(w, n=1):
    send(w, "start")
    shots = [
        {
            "shot_id": str(i),
            "segment_ids": ["seg"],
            "start_ms": i * 100,
            "end_ms": (i + 1) * 100,
            "actions": [],
            "anchors": [],
            "card_refs": [],
            "material_slots": [],
            "entry_state": {},
            "exit_state": {},
        }
        for i in range(n)
    ]
    return {
        "plan": {
            "schema": "visual_plan.v1",
            "revision_id": "plan",
            "style": {},
            "scenes": [{}],
            "narrative_goal": "demo",
            "continuity_rules": [],
            "query_ids": [],
            "decisions": [],
        },
        "storyboard": {
            "schema": "storyboard.v1",
            "plan_revision_id": "plan",
            "shots": shots,
            "groups": [
                {"group_id": str(i), "shot_ids": [str(i)], "depends_on": []} for i in range(n)
            ],
        },
    }


def ready(w, n=1):
    send(w, "submit_plan", **plan(w, n))
    send(w, "approve_plan")
    return w.dispatch()


def done(t):
    return {
        "schema": "production_result.v1",
        "attempt_id": t.attempt_id,
        "input_digest": t.input_digest,
        "status": "completed",
        "source_artifact_id": "src",
        "preview_artifact_id": "preview",
        "keyframes": ["frame"],
        "checks": {"ok": True},
    }


def cut(w, t):
    send(
        w,
        "submit_cut",
        schema="cut.v1",
        revision_id="cut",
        manifest_revision="m",
        group_versions=[t.attempt_id],
        audio_id="a",
        subtitle_id=None,
        duration_ms=100,
        preview_artifact_id="movie",
        checks={"ok": True},
        export_digest="a" * 64,
    )


def test_approval(tmp_path):
    w = make(tmp_path)
    send(w, "submit_plan", **plan(w))
    assert not w.dispatch()
    c = cmd(w, "approve_plan")
    with pytest.raises(Rejected):
        w.command(c, actor="director")
    first = w.command(c, actor="user")
    (t,) = w.dispatch()
    assert make(tmp_path).command(c, actor="user") == first
    with pytest.raises(Rejected):
        w.command(dict(c, payload={"other": True}), actor="user")
    assert not w.dispatch()
    w.finish(done(t))
    cut(w, t)
    with pytest.raises(Rejected):
        send(w, "export", digest="a" * 64)
    send(w, "approve_cut")
    send(w, "export", digest="a" * 64)
    assert w.snapshot()["state"] == "exported"
    assert [e["seq"] for e in w.events(1)] == list(range(2, w.snapshot()["version"] + 1))


def test_restart(tmp_path):
    w = make(tmp_path)
    a, b = ready(w, 3)
    w.finish(done(a))
    w = make(tmp_path)
    w.recover(lambda task: False)
    send(w, "retry", group_id="1")
    x, y = w.dispatch()
    assert {x.group_id, y.group_id} == {"1", "2"}
    assert not w.finish(done(b))
    send(w, "cancel")
    assert not w.finish(done(x))
    assert not w.dispatch()


def test_lock_and_undo(tmp_path):
    w = make(tmp_path)
    (t,) = ready(w)
    w.finish(done(t))
    cut(w, t)
    send(w, "approve_cut")
    send(w, "lock", group_id="0")
    with pytest.raises(Rejected, match="locked"):
        send(w, "edit", group_id="0", instruction="slower")
    send(w, "unlock", group_id="0")
    send(w, "edit", group_id="0", instruction="slower")
    assert not w.snapshot()["approved_cut"]
    with pytest.raises(Rejected):
        send(w, "export", digest="a" * 64)
    (old,) = w.dispatch()
    send(w, "undo")
    assert not w.finish(done(old))
    assert w.dispatch()[0].inputs["instruction"] == ""


def test_sessions(tmp_path):
    w = make(tmp_path)
    (t,) = ready(w)
    m = MockSession()
    r = w.run_turn(m, "review")
    assert make(tmp_path).run_turn(m, "continue")["thread_id"] == r["thread_id"]
    assert len(list(m.subscribe(1))) == 1

    class Lost:
        def start(self, *args):
            raise QuotaExceeded()

    for i in range(2):
        with pytest.raises(QuotaExceeded):
            w.run_turn(Lost(), "work", t)
        assert w.snapshot()["groups"]["0"]["blocked_reason"] == "quota_exhausted"
        if not i:
            send(w, "retry", group_id="0")
            (t,) = w.dispatch()
    with pytest.raises(Rejected):
        send(w, "retry", group_id="0")


def test_group_turn_survives_other_group_edit(tmp_path):
    w = make(tmp_path)
    a, b = ready(w, 2)

    class EditingSession(MockSession):
        def start(self, *args):
            send(w, "edit", group_id=b.group_id, instruction="new style",
                 boundary_changed=False)
            return super().start(*args)

    receipt = w.run_turn(EditingSession(), "produce", a)
    assert w.snapshot()["threads"]["group." + a.group_id]["turn_id"] == receipt["turn_id"]
    assert w.finish(done(a))
    assert not w.finish(done(b))


def test_group_turn_rejects_own_superseded_attempt(tmp_path):
    w = make(tmp_path)
    (a,) = ready(w)

    class EditingSession(MockSession):
        def start(self, *args):
            send(w, "edit", group_id=a.group_id, instruction="new style",
                 boundary_changed=False)
            return super().start(*args)

    with pytest.raises(Rejected, match="obsolete turn"):
        w.run_turn(EditingSession(), "produce", a)
    assert not w.finish(done(a))


def test_render_retry_reuses_saved_scene(tmp_path, monkeypatch):
    import json

    from perihelion.runtime.studio_engine import render

    w = make(tmp_path)
    (first,) = ready(w)
    path = tmp_path / first.attempt_id
    path.mkdir()
    scene = {"group_id": first.group_id, "html": "<div>existing</div>", "css": "", "js": ""}
    (path / "scene.json").write_text(json.dumps(scene), encoding="utf8")
    w.finish(dict(done(first), status="blocked", reason="render.interrupted"))
    send(w, "retry", group_id=first.group_id)
    (retry,) = w.dispatch()
    assert retry.inputs["retry_render_attempt"] == first.attempt_id

    class Prefs:
        def recall(self, *args, **kwargs):
            return {"effective": {}}

    def no_model(*args, **kwargs):
        pytest.fail("render-only retry called Codex")

    def fake_render(root, task, motion, **kwargs):
        assert motion == scene
        return done(task)

    monkeypatch.setattr("perihelion.render.freeform.render_scene", fake_render)
    render(w, tmp_path, retry, Prefs(), no_model)
    assert w.snapshot()["groups"][first.group_id]["status"] == "completed", w.snapshot()["groups"][first.group_id].get("blocked_reason")


def test_rpc(tmp_path):
    calls = []

    class RPC:
        def call(self, method, params):
            calls.append(method)
            return {"thread": {"id": "thread"}, "turn": {"id": "turn"}}

        notify = call

    a = AppSession(RPC(), tmp_path)
    a.start("director", "test", "thread")
    assert calls == ["initialize", "initialized", "thread/resume", "turn/start"]


@pytest.mark.parametrize("dep", ["unknown", "0"])
def test_bad_graph(tmp_path, dep):
    w = make(tmp_path)
    p = plan(w)
    p["storyboard"]["groups"][0]["depends_on"] = [dep]
    with pytest.raises(Rejected):
        send(w, "submit_plan", **p)
    assert w.snapshot()["state"] == "planning"


def test_pause_and_paths(tmp_path):
    w = make(tmp_path)
    (t,) = ready(w)
    send(w, "pause")
    assert not w.dispatch()
    with pytest.raises(ValueError):
        w.finish(dict(done(t), preview_artifact_id="../escape"))
    w.finish(done(t))
    send(w, "resume")
    assert w.snapshot()["state"] == "composing"


def test_race_and_studio(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi import FastAPI, HTTPException

    from perihelion.runtime.studio import register_v4

    w = make(tmp_path)
    send(w, "submit_plan", **plan(w, 4))
    service = register_v4(
        FastAPI(), create=lambda *_: w, resolve=lambda key, req: w if req else None
    )
    with pytest.raises(HTTPException):
        service.snapshot("w", None)
    c = cmd(w, "approve_plan")
    service.command(c, True)
    with ThreadPoolExecutor(4) as pool:
        tasks = [task for batch in pool.map(lambda _: w.dispatch(), range(4)) for task in batch]
    assert len({t.group_id for t in tasks}) == len(tasks) == 2
    assert len(service.snapshot("w", True)["groups"]) == 4
    assert service.command(c, True)["state"] == "producing"


def test_disconnect_and_missing(tmp_path):
    w = make(tmp_path)
    a, b = ready(w, 2)

    class Lost:
        def start(self, *args):
            raise ConnectionError()

    with pytest.raises(ConnectionError):
        w.run_turn(Lost(), "produce", a)
    w.finish(
        {
            "schema": "production_result.v1",
            "status": "blocked",
            "reason": "MISSING_ASSET",
            "attempt_id": b.attempt_id,
            "input_digest": b.input_digest,
        }
    )
    assert [w.snapshot()["groups"][k]["blocked_reason"] for k in ("0", "1")] == [
        "disconnected",
        "MISSING_ASSET",
    ]
    send(w, "retry", group_id="1")
    (t,) = w.dispatch(assets={"1": ["asset"]})
    assert t.group_id == "1"


def test_local_production(tmp_path):
    from test_v4_c import five

    from perihelion.render.production import Workspace, digest
    from perihelion.runtime import assembly as media
    from perihelion.runtime.assembly_agent import FakeDirector

    root = tmp_path / "media"
    root.mkdir()
    ws = Workspace(root)
    w = Workflow(Store(tmp_path), "p", "w", "j", verify=ws.verify)
    data = plan(w)
    data["storyboard"]["groups"][0]["group_id"] = "memory"
    data["storyboard"]["shots"][0]["end_ms"] = 6000
    send(w, "submit_plan", **data)
    send(w, "approve_plan")
    (t,) = w.dispatch()
    motion = five()[0]["motion"]
    motion["project_id"] = "p"
    run = w.snapshot()["run_id"]
    result = ws.render(t, motion, project_id="p", run_id=run)
    assert result["status"] == "completed", result
    assert w.finish(result)
    media.run(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=6", str(root / "voice.wav")
    )
    (root / "sub.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nmemory\n", encoding="utf8")

    def ref(n):
        return {"artifact_id": n, "sha256": media.sha(root / n)}

    req = media.Request(
        project_id="p",
        workflow_run_id=run,
        manifest_revision=1,
        assembly_id="mix",
        audio=ref("voice.wav"),
        silent=False,
        subtitles=ref("sub.srt"),
        subtitle_mode="soft_srt",
        style={},
        segments=[
            dict(
                **ref(t.attempt_id + "/media/preview.mp4"),
                segment_id="memory",
                revision_id=t.attempt_id,
                start_ms=0,
                end_ms=6000,
                source_out_ms=6000,
                approved=True,
                locked=True,
                captions_baked=False,
                actions=[],
                source_actions=[],
            )
        ],
    ).model_dump()
    movie = ws.cut(
        req,
        {
            "manifest_sha256": digest(req),
            "manifest_revision": 1,
            "attempt_id": "mix",
            "revision_id": "cut",
        },
        FakeDirector(),
    )
    assert ws.verify(movie), movie
    send(w, "submit_cut", **movie)
    send(w, "approve_cut")
    send(w, "export", digest=movie["export_digest"])
