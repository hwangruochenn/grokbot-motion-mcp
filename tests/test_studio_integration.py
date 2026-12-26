import json
import time
import wave
from io import BytesIO
from queue import Queue

import pytest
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
            {
                "method": "item/completed",
                "params": {
                    "threadId": "w",
                    "turnId": turn,
                    "item": {"type": "agentMessage", "text": json.dumps({"turn": turn})},
                },
            }
        )
    q.put(
        {
            "method": "turn/completed",
            "params": {"threadId": "w", "turn": {"id": "t", "status": "completed"}},
        }
    )
    from types import SimpleNamespace

    assert answer(SimpleNamespace(events=q), {"thread_id": "w", "turn_id": "t"}) == {"turn": "t"}


@pytest.mark.parametrize("use_srt", [False, True])
def test_http_flow(setup, request, use_srt):  # noqa: F811 - pytest fixture
    import tempfile
    from pathlib import Path

    td = tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="studio-test-")
    request.addfinalizer(td.cleanup)
    tmp_path = Path(td.name)
    d, segment, _ = setup
    app = FastAPI()
    app.include_router(router)
    errors = []

    direction = "数字逐位翻动，留出两秒读数"
    srt_lines = [(400, 2450), (3100, 5450)]
    cue_ids = ["S001", "S002"] if use_srt else ["S1"]
    from perihelion.projects.alignment import Subtitle, render_srt
    srt_text = render_srt([
        Subtitle(id=key, text=part+"。", start_ms=a, end_ms=b)
        for key, part, (a, b) in zip(["S001", "S002"], d.lines["S2"].text.strip("。").split("。"), srt_lines)
    ])

    def model(w, folder, role, data, task=None, images=()):
        if role == "director":
            assert data["project_direction"] == direction
            if use_srt:
                assert data["timeline"] == {"source": "srt", "start_ms": 0, "end_ms": 6000}
                assert [(x["start_ms"], x["end_ms"]) for x in data["subtitles"]] == srt_lines
        if role == "producer":
            assert any(rule.get("project_direction") == direction for rule in data["rules"])
            if use_srt:
                timing = next(rule for rule in data["rules"] if "subtitle_timing" in rule)
                assert timing["group_start_ms"] == 0
                assert timing["group_end_ms"] == 6000
                assert [(x["start_ms"], x["end_ms"]) for x in timing["subtitle_timing"]] == srt_lines
        if "segment_schema" in data:
            seg = json.loads(segment.model_dump_json().replace("S2", cue_ids[0]))
            seg["subtitle_ids"] = cue_ids
            return {"segments": [seg]}
        if "choices" in data:
            q = data["choices"][0]
            b = json.loads(board(q).model_dump_json().replace("S2", cue_ids[0]))
            if use_srt:
                # The model omitted only the leading/trailing silence.
                b["shots"][0]["start_ms"] = 400
                b["shots"][0]["actions"][0]["at_ms"] = 400
                b["shots"][-1]["end_ms"] = 5450
            return {"plan": proposal(q).model_dump(), "board": b}
        if role == "producer":
            return five()[0]["motion"]
        if role == "composer":
            return {"action": "assemble" if "manifest" in data else "accept"}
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
        "/studio-v4", json={"text": d.lines["S2"].text.replace("。", "，"), "media_ids": [audio],
                                 "title": "  第一期  ", "direction": direction, "srt": srt_text if use_srt else ""}
    )
    assert res.status_code == 200, res.text
    key = res.json()["workflow_id"]
    assert client.get("/v4-projects").json() == [{"id": key, "title": "第一期"}]
    assert res.json()["direction"] == direction
    path = "/studio-v4/" + key
    if use_srt:
        assert res.json()["timing_source"] == "srt"
        assert res.json()["duration_ms"] == 6000
        root = next((tmp_path / "host").glob(f"*/{key}"))
        assert (root / "input.srt").read_text("utf8") == srt_text
        assert (root / "sub.srt").read_text("utf8") == srt_text
        brief = json.loads((root / "brief.json").read_bytes())
        assert [(x["start_ms"], x["end_ms"]) for x in brief["lines"]] == srt_lines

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
            json={
                "schema": "command.v1",
                "workflow_id": key,
                "project_id": key,
                "command_id": uid(),
                "expected_version": v["version"],
                "target_revision_id": v["revision_id"],
                "op": op,
                "payload": payload,
            },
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

    from perihelion.render import freeform
    from perihelion.runtime.studio_engine import render

    calls, results = [], []
    workflow = SimpleNamespace(snapshot=lambda: {"project_id": "p", "run_id": "r"},
                               events=list, finish=results.append)
    task = SimpleNamespace(inputs={"shots": [{"start_ms": 0, "end_ms": 2000, "card_refs": []}]},
                           group_id="g", plan_revision_id="v", attempt_id="a", input_digest="i", adjacent_state={})
    prefs = SimpleNamespace(recall=lambda *a, **kw: {"effective": {}})

    def model(w, folder, role, data, task):
        calls.append(role)
        return {"html": "<div>Preview</div>"}

    def fake_render(root, task, motion, *, assets):
        assert motion["css"] == motion["js"] == ""
        return {"status": "completed"}

    monkeypatch.setattr(freeform, "render_scene", fake_render)
    render(workflow, tmp_path, task, prefs, model)
    assert results == [{"status": "completed"}]
    assert calls == ["producer"]

def test_new_video_draft(tmp_path):
    app = FastAPI()
    app.include_router(router)
    install(app, tmp_path, runner=lambda *args: None)
    headers = {"X-Studio": "creator"}
    client = TestClient(app, headers=headers)
    assert TestClient(app).get("/v4-setup").status_code == 403
    setup_data = client.get("/v4-setup").json()
    assert setup_data["srt_import"] is True
    scope = setup_data["draft_scope"]
    assert client.get("/v4-setup").json()["draft_scope"] == scope
    assert TestClient(app, headers=headers).get("/v4-setup").json()["draft_scope"] != scope
    text = "今天测试。\n分两句话！"
    preview = client.post("/v4-outline", json={"text": text}).json()
    assert len(preview) == 2
    assert client.post("/v4-outline", json={"text": text, "duration_ms": 6000}).json()[-1]["end_ms"] == 6000
    for data in [{"text": " "}, {"text": text, "duration_ms": 800}, {"text": "好"*17000}]:
        assert client.post("/v4-outline", json=data).status_code == 422
    assert not list(tmp_path.iterdir())
    assert client.post("/studio-v4", json={"text":text, "direction":"a"*2001}).status_code == 422
    response = client.post("/studio-v4", json={"text": text})
    assert response.status_code == 200
    key = response.json()["workflow_id"]
    path = next(tmp_path.glob(f"*/{key}/brief.json"))
    assert json.loads(path.read_bytes())["lines"] == preview
    assert client.get("/v4-projects").json()[0]["title"] == text
    for _ in range(100):
        if not app.state.studio_v4.busy:
            break
        time.sleep(0.02)

def test_srt_only_and_invalid_timing(tmp_path):
    app = FastAPI()
    app.include_router(router)
    install(app, tmp_path, runner=lambda *args: None)
    client = TestClient(app, headers={"X-Studio":"creator"})
    srt = "\ufeff1\r\n00:00:00,500 --> 00:00:02,123\r\n看这里\r\n\r\n2\r\n00:00:03,010 --> 00:00:04,567\r\n第二句\r\n"
    preview = client.post("/v4-outline", json={"srt":srt}).json()
    assert [x["text"] for x in preview] == ["看这里", "第二句"]
    assert [(x["start_ms"],x["end_ms"]) for x in preview] == [(500,2123),(3010,4567)]
    for bad in [
        {"srt":srt,"duration_ms":4500},
        {"srt":srt.replace("00:00:03,010","00:00:02,000")},
        {"srt":srt.replace("00:00:04,567","00:00:02,000")},
        {"srt":"invalid"},
        {"srt":" "},
    ]:
        assert client.post("/v4-outline", json=bad).status_code == 422
    assert not list(tmp_path.iterdir())
    response = client.post("/studio-v4", json={"srt":srt})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["timing_source"] == "srt"
    assert result["duration_ms"] == 4567
    assert "仅可预览" in " ".join(result["messages"])
    path = next(tmp_path.glob(f"*/{result['workflow_id']}/brief.json"))
    brief = json.loads(path.read_bytes())
    assert brief["text"] == "看这里\n第二句"
    assert brief["lines"] == preview
    assert not brief.get("audio")
    for _ in range(100):
        if not app.state.studio_v4.busy:
            break
        time.sleep(0.02)


@pytest.mark.parametrize("backend", ["offline", "hyperframes"])
def test_offline_browser_render(tmp_path,monkeypatch,backend):
    import os
    from pathlib import Path

    from test_v4_a import make, ready

    from perihelion.render import freeform

    base=Path(os.environ.get("OPENMOTION_ROOT",Path(freeform.__file__).resolve().parents[4]/"openmotion"))
    chrome=Path(os.environ.get("HYPERFRAMES_BROWSER_PATH",Path.home()/"AppData/Local/Google/Chrome/Application/chrome.exe"))
    if not (chrome.is_file() and (base/"node_modules/puppeteer-core/package.json").is_file() and (base/"library/brand-kits/assets/gsap.min.js").is_file()):
        pytest.skip("requires local hyperframes/chrome renderer")
    if backend == "hyperframes" and not (base / "node_modules/hyperframes/bin/hyperframes.mjs").is_file():
        pytest.skip("requires local hyperframes/chrome renderer")
    monkeypatch.setenv("PERIHELION_RENDER_BACKEND",backend)
    task,=ready(make(tmp_path))
    result=freeform.render_scene(tmp_path,task,{"html":"<b>Preview</b>","css":"","js":""})
    assert result["status"]=="completed"
    stream = next(v for v in freeform.assembly.probe(tmp_path / task.attempt_id / "media/preview.mp4") if v["codec_type"] == "video")
    assert (stream["width"], stream["height"]) == (1920, 1080)
