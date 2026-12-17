import subprocess

import pytest
from fastapi.testclient import TestClient

from perihelion.runtime import assembly as a
from perihelion.runtime import creator as c
from perihelion.runtime.studio import app


def test_review(tmp_path, monkeypatch):
    monkeypatch.setattr(c, "ROOT", tmp_path)
    from pathlib import Path

    db = Path(__file__).resolve().parents[1] / "data" / "perihelion.db"
    if not db.exists():
        pytest.skip("requires local read-only card library")
    from perihelion.runtime import pipeline

    settings = c.get_settings().model_copy(update={"db_path": db})
    for mod in (c, pipeline):
        monkeypatch.setattr(mod, "get_settings", lambda: settings)
    client = TestClient(app, headers={"x-studio": "creator"})
    d = client.post("/jobs", json={"text": "感知、规划、记忆。\n检索、排序、生成。"}).json()
    key = d["id"]
    root = tmp_path / key
    url = "/m8/" + key
    client.post("/jobs/" + key, json={"version": 0, "action": "auto"})

    def get():
        return client.get(url).json()

    def post(op, index=0, status=200, **kw):
        r = client.post(url, json=dict(op=op, index=index, version=get()["version"], **kw))
        assert r.status_code == status, r.text[:300]
        return get()

    assert not get()["error"], get()["error"]
    d = post("open")
    assert len(d["parts"]) == 2
    post("lock", 1)
    old = get()["parts"][1]
    for focus in (1, 2):
        d = post(
            "edit", labels=["感知", "规划", "长期记忆"], focus=focus, intent=d["parts"][0]["intent"]
        )
        assert not d["error"], d["error"]
        assert d["parts"][1] == old
    post("lock")
    post("edit", status=422)
    post("local", status=422)
    v = get()["version"]
    d = post("local", silent=True)
    assert not d["error"], d["delivery"]
    result = d["delivery"]["result"]
    assert result["status"] == "export_verified"
    assert client.post(url, json={"op": "local", "version": v, "silent": True}).status_code == 409
    assert post("local", silent=True)["version"] == d["version"]
    assert client.get(url + "/media/download").status_code == 409
    post("commit", digest=result["request_sha256"])
    assert client.get(url + "/media/download").is_success
    post("revoke", digest=result["request_sha256"])
    m = a.Request.model_validate(d["delivery"]["request"])
    for segment, p in zip(m.segments, d["parts"], strict=True):
        expected = {
            j
            for shot in p["board"]["shots"]
            for source in shot["sources"]
            for j in source["indices"]
        }
        assert {j for s in segment.source_actions for j in s["action_indices"]} == expected
    voice = root / "voice.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=6", str(voice)],
        check=True,
    )
    m.audio = a.File(artifact_id="voice.wav", sha256=a.sha(voice))
    m.silent = False
    folder = root / "audio"
    folder.mkdir()
    out = a.compose(root, m, folder)
    assert out["status"] == "export_verified", out
    assert out["checks"]["audio_tracks"] == 1
    voice.unlink()
    with pytest.raises(ValueError):
        a.files(root, m)
    post("unlock")
    post("commit", status=422, digest=result["request_sha256"])
    post("split", split_at=3, boundary_ms=1500)
    assert len(get()["parts"]) == 3
    post("undo")
    assert len(get()["parts"]) == 2
    with monkeypatch.context() as mock:

        def fail(*args):
            raise ValueError("单段渲染失败")

        mock.setattr(c, "render_part", fail)
        assert post("retry")["parts"][0]["failure"]
    assert post("retry")["parts"][0]["path"]
    assert get()["parts"][1] == old


def test_paths(tmp_path):
    for name in ("../x.mp4", ".env", "x.db", "C:/test.mp4"):
        with pytest.raises(ValueError):
            a.path_for(tmp_path, name)


def test_legacy_and_srt(tmp_path, monkeypatch):
    from perihelion.runtime.review8 import migrate

    monkeypatch.setattr(c, "ROOT", tmp_path)
    old = {"id": "a" * 32, "brief": {"text": "测试"}, "stage": 3, "parts": [{"ms": 3210}]}
    migrate(old)
    first = old["parts"][0]["segment_id"]
    migrate(old)
    assert old["legacy_snapshot"] and old["parts"][0]["segment_id"] == first
    b = {"brief": {"text": "测试", "srt": "1\n00:00:00,000 --> 00:00:03,210\n测试\n"}}
    c.analyze(b)
    assert b["parts"][0]["ms"] == 3210
    client = TestClient(app, headers={"x-studio": "creator"})
    key = client.post("/jobs", json=b["brief"]).json()["id"]
    import wave

    audio = tmp_path / "input.wav"
    with wave.open(str(audio), "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        f.writeframes(bytes(16000))
    assert (
        client.post(f"/m8/{key}/import/voice?ext=wav", content=audio.read_bytes())
        .json()["voice"]
        .endswith(".wav")
    )
    assert client.post(f"/m8/{key}/import/asset?ext=db", content=b"bad").status_code == 422


def test_director_offline(monkeypatch):
    from perihelion.projects.intent_analysis import ModelReply
    from perihelion.runtime import assembly_agent as module

    class Fixture:
        name = "offline"

        def __init__(self, settings, client):
            pass

        def __call__(self, system, payload, schema):
            assert "manifest" in payload
            return ModelReply(
                '{"action":"accept"}' if "checks" in payload else '{"action":"assemble"}'
            )

    monkeypatch.setattr(module, "IntentModel", Fixture)
    agent = module.Director(None)
    assert agent.plan({"frames": 180}) == "assemble"
    assert agent.review({"decoded_edges": 2}) == "accept"
    assert len(agent.calls) == 2
