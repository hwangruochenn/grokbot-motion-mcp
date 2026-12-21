from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime import taste
from perihelion.runtime import visual_review as vr


def test_review_clip(tmp_path, monkeypatch):
    root = tmp_path / "videos"
    root.mkdir()
    (root / "a.mp4").touch()
    owner = tmp_path / "owner"
    settings = SimpleNamespace(studio_media_root=tmp_path, vision_api_key="test",
                               vision_model="fake", vision_base_url="https://example.invalid/v1")
    monkeypatch.setattr(vr, "get_settings", lambda: settings)
    asset = {"id": "a", "start": 100, "end": 3000, "preview": "/media/videos/a.mp4"}
    monkeypatch.setattr(taste, "sources", lambda o, media=True: [asset] if o == owner else [])
    calls = []

    def sample(path, start, end):
        assert path == root / "a.mp4" and (start, end) == (200, 2200)
        return [b"one", b"two"]

    def post(url, *, json, **kwargs):
        calls.append(url)
        assert len(json["messages"][1]["content"]) == 3
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": '{"observation":"双窗淡出","reuse":"突出结论","facets":["布局"],"name":"结论浮现","scene":"summary","folder":"结论与总结"}'}}]})

    monkeypatch.setattr(vr, "sample", sample)
    monkeypatch.setattr(vr.httpx, "post", post)
    app = FastAPI()
    taste.install(app, SimpleNamespace(owner=lambda r: tmp_path / r.headers.get("owner", "owner")))
    c = TestClient(app, headers={"X-Studio": "creator"})
    body = {"uid": "a", "start": 200, "end": 2200, "note": "这里好看"}
    url = "/v4-taste/analyze"
    assert c.post(url, json=body, headers={"owner":"b"}).status_code == 404
    assert c.post(url, json=body, headers={"X-Studio":"bad"}).status_code == 403
    assert c.post(url, json=dict(body, end=3500)).status_code == 422
    result = c.post(url, json=body).json()
    assert result["scene"] == "summary" and len(calls) == 1
    assert not owner.exists()
    clip = dict(body, recipe={"name": result["name"],"scene": result["scene"]},
                facets=result["facets"],insight=result)
    assert c.post("/v4-taste/edit", json={"versions": {"a":0}, "clips": [clip],
                                               "folder": result["folder"]}).is_success
    entry = taste.records(owner)["a"]
    assert entry["clips"][0]["note"] == body["note"]
    assert entry["clips"][0]["insight"]["reuse"] == "突出结论"
    monkeypatch.setattr(taste.learning, "beats", lambda k: [])
    recipes = taste.learning.recipes({"a":entry}, [{"frame":{"discourse_tag":"summary"}}])
    assert recipes["summary"][0]["insight"]["observation"] == "双窗淡出"
    def fail(*args, **kwargs):
        raise httpx.ConnectError("no network")
    monkeypatch.setattr(vr.httpx, "post", fail)
    assert c.post(url, json=body).status_code == 502
    assert taste.records(owner)["a"] == entry
