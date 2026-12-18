import json
import time
import wave
from io import BytesIO
from queue import Queue

from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_v4_b import board, proposal, setup  # noqa: F401
from test_v4_c import five

from perihelion.runtime.creator import router
from perihelion.runtime.store import uid
from perihelion.runtime.studio_engine import advance, answer
from perihelion.runtime.studio_host import install


def test_answer():
    q = Queue()
    for turn in ["wrong", "t"]:
        q.put(
            dict(
                method="item/completed",
                params=dict(
                    threadId="w",
                    turnId=turn,
                    item=dict(type="agentMessage", text=json.dumps({"turn": turn})),
                ),
            )
        )
    q.put(
        dict(
            method="turn/completed",
            params=dict(threadId="w", turn=dict(id="t", status="completed")),
        )
    )
    from types import SimpleNamespace

    assert answer(SimpleNamespace(events=q), dict(thread_id="w", turn_id="t")) == dict(turn="t")


def test_http_flow(setup, request):
    import tempfile
    from pathlib import Path

    td = tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="studio-test-")
    request.addfinalizer(td.cleanup)
    tmp_path = Path(td.name)
    d, segment, _ = setup
    app = FastAPI()
    app.include_router(router)
    errors = []

    def model(w, folder, role, data, task=None, images=()):
        if "segment_schema" in data:
            return {"segments": [json.loads(segment.model_dump_json().replace("S2", "S1"))]}
        if "choices" in data:
            q = data["choices"][0]
            return dict(
                plan=proposal(q).model_dump(),
                board=json.loads(board(q).model_dump_json().replace("S2", "S1")),
            )
        if role == "producer":
            return five()[0]["motion"]
        if role == "composer":
            return dict(action="assemble" if "manifest" in data else "accept")
        assert images
        return {"pass": True}

    def runner(*args):
        try:
            advance(*args, model=model, retriever=d.reader)
        except Exception as e:
            errors.append(e)
            raise

    install(app, tmp_path / "host", runner=runner)
    headers = {"X-Studio": "creator"}
    client = TestClient(app, headers=headers)
    voice = BytesIO()
    with wave.open(voice, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        out.writeframes(bytes(6 * 32000))
    audio = client.post("/v4-audio?ext=wav", content=voice.getvalue()).json()["id"]
    res = client.post(
        "/studio-v4", json=dict(text=d.lines["S2"].text.replace("。", "，"), media_ids=[audio])
    )
    assert res.status_code == 200, res.text
    key = res.json()["workflow_id"]
    path = "/studio-v4/" + key

    def wait(state):
        for _ in range(400):
            if errors:
                raise errors[0]
            if not app.state.studio_v4.busy:
                break
            time.sleep(0.1)
        view = client.get(path).json()
        assert view["state"] == state, view
        return view

    def post(v, op, **payload):
        r = client.post(
            path,
            json=dict(
                schema="command.v1",
                workflow_id=key,
                project_id=key,
                command_id=uid(),
                expected_version=v["version"],
                target_revision_id=v["revision_id"],
                op=op,
                payload=payload,
            ),
        )
        assert r.status_code == 200, r.text

    v = wait("awaiting_plan")
    assert TestClient(app, headers=headers).get(path).status_code == 404
    post(v, "approve_plan")
    cut = wait("awaiting_cut")
    assert client.get(cut["preview"]).content[4:8] == b"ftyp"
    assert client.get(cut["preview"] + "?download=true").status_code == 409
    post(cut, "edit", group_id="g", scope="global", instruction="轻微回弹")
    new = wait("awaiting_cut")
    assert new["preferences"][0]["status"] == "active"
    assert new["revision_id"] != cut["revision_id"]
    assert not new["exportable"]
    post(new, "approve_cut")
    assert wait("accepted")["preview"] == new["preview"]

def test_freeform_no_editorial_gate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from perihelion.runtime.studio_engine import render
    from perihelion.render import freeform

    calls, results = [], []
    workflow = SimpleNamespace(snapshot=lambda: dict(project_id="p", run_id="r"),
                               events=lambda: [], finish=results.append)
    task = SimpleNamespace(inputs=dict(shots=[dict(start_ms=0, end_ms=2000, card_refs=[])]),
                           group_id="g", plan_revision_id="v", attempt_id="a", input_digest="i", adjacent_state={})
    prefs = SimpleNamespace(recall=lambda *a, **kw: dict(effective={}))

    def model(w, folder, role, data, task):
        calls.append(role)
        return dict(html="<div>Preview</div>")

    def fake_render(root, task, motion, *, assets):
        assert motion["css"] == motion["js"] == ""
        return dict(status="completed")

    monkeypatch.setattr(freeform, "render_scene", fake_render)
    render(workflow, tmp_path, task, prefs, model)
    assert results == [dict(status="completed")]
    assert calls == ["producer"]
