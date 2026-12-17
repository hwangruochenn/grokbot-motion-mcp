"""Exercise the Studio HTTP contract without credentials or network calls."""
from fastapi.testclient import TestClient

from perihelion.runtime import creator
from perihelion.runtime.studio import app


def test_local_studio(tmp_path, monkeypatch):
    monkeypatch.setattr(creator, "ROOT", tmp_path)
    client = TestClient(app)
    body = {"text": "方案有三种：步行、骑车、坐车。其中骑车最快。\n现在开始出发。"}
    assert client.post("/jobs", json=body).status_code == 403
    client.headers.update({"x-studio": "creator"})
    job = client.post("/jobs", json=body).json()
    url = "/jobs/" + job["id"]
    cmd = {"version": 0, "action": "step"}
    assert client.post(url, json=cmd).is_success
    state = client.get(url).json()
    assert state["parts"][0]["labels"] == ["步行", "骑车", "坐车"]
    assert state["parts"][0]["focus"] == 2
    assert len(state["parts"]) == 2
    assert client.post(url, json=cmd).status_code == 409
    assert client.get(url + "/movie").status_code == 404
    assert client.get("/jobs").json()[0]["stage"] == 1
