import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime.curated_library import (
    get,
    install_curated,
    list_cards,
    planning_cards,
    producer_cards,
    save,
)
from perihelion.runtime.studio_v4 import StudioV4


@pytest.fixture
def project(tmp_path):
    owner = tmp_path / "owner"
    root = owner / "project"
    attempt = "a" * 32
    folder = root / attempt
    (folder / "media").mkdir(parents=True)
    (folder / "scene.json").write_text(
        json.dumps({"html": "<div>old content</div>", "css": "", "js": "tl.to({},{});"}),
        encoding="utf8",
    )
    (folder / "media" / "preview.mp4").write_bytes(b"video")
    (folder / "media" / "shot1.jpg").write_bytes(b"poster")
    shots = [
        {"shot_id": "s1", "start_ms": 1000, "end_ms": 3000, "actions": [{"action": "入场"}], "card_refs": []},
        {"shot_id": "s2", "start_ms": 3000, "end_ms": 5000, "actions": [{"action": "聚焦"}], "card_refs": []},
    ]
    state = {
        "workflow_id": "w", "project_id": "p", "revision_id": "r", "version": 1, "state": "paused",
        "board": {"shots": shots}, "locked": [], "history": [],
        "groups": {"group_01": {"status": "completed", "shot_ids": ["s1","s2"], "depends_on": [],
                                 "result": {"attempt_id":attempt}}},
    }
    w = SimpleNamespace(snapshot=lambda: state, store=SimpleNamespace(root=root), capacity=1)
    payload = {"op": "save", "workflow_id": "w", "group_id": "group_01", "shot_id": "s2",
                   "attempt_id": attempt, "title": "聚焦卡", "note": "先展示再聚焦"}
    return owner, w, payload


def test_save_and_reuse(project, tmp_path):
    owner, w, payload = project
    card = save(owner, w, payload)
    assert card["clip_start_ms"] == 2000 and card["clip_end_ms"] == 4000
    assert card["source_kind"] == "自主设计"
    assert save(owner, w, payload)["id"] == card["id"]
    assert len(list_cards(owner)) == 1
    assert not list_cards(tmp_path / "different-owner")
    assert planning_cards(owner, "聚焦")[0]["id"] == card["id"]
    ref = producer_cards(owner, [card["id"]])[0]
    assert ref["scene"]["html"] == "<div>old content</div>"
    assert ref["clip_start_ms"] == 2000
    # Collected source stays available even if the project source is replaced.
    (w.store.root / payload["attempt_id"] / "scene.json").unlink()
    assert producer_cards(owner, [card["id"]])[0] == ref


def test_curated_http(project):
    owner, w, payload = project
    host = SimpleNamespace(owner=lambda request: owner, _authorized=lambda key, request: w)
    app = FastAPI()
    install_curated(app, host)
    client = TestClient(app, headers={"X-Studio": "creator"})
    result = client.post("/v4-curated", json=payload)
    assert result.status_code == 200
    c = result.json()
    assert client.get(c["preview"]).content == b"video"
    assert client.get(c["poster"]).content == b"poster"
    assert client.post("/v4-curated", json={**payload, "attempt_id":"b"*32}).status_code == 409
    assert client.post("/v4-curated", json={"op":"update","id":c["id"],"title":"新名称","note":""}).status_code == 200
    assert client.get("/v4-curated").json()[0]["title"] == "新名称"
    assert client.post("/v4-curated", json={"op":"remove","id":c["id"]}).status_code == 200
    assert not client.get("/v4-curated").json()
    assert not planning_cards(owner, "聚焦")
    # Previously selected cards remain available to existing plans.
    assert producer_cards(owner,[c["id"]])
    assert get(owner,c["id"])["archived"]


def test_curated_source_in_snapshot(project):
    owner, w, payload = project
    c = save(owner,w,payload)
    w.snapshot()["board"]["shots"][1]["curated_card_ids"] = [c["id"]]
    view = StudioV4(None,lambda *_:w).snapshot("w",None)
    assert view["groups"][0]["motion_shots"][1]["curated_card_ids"] == [c["id"]]


def test_exact_feedback_clip_preserves_interval_and_original_favorite(project):
    owner, w, payload = project
    original = save(owner, w, payload)
    cut = save(owner, w, dict(payload, group_ms=[1500, 2900], note="喜欢过渡的节奏"))
    assert cut["id"] != original["id"]
    assert (cut["clip_start_ms"], cut["clip_end_ms"], cut["duration_ms"]) == (1500, 2900, 1400)
    assert cut["shot_ids"] == ["s1", "s2"]
    assert get(owner, original["id"])["note"] == payload["note"]
    assert producer_cards(owner, [cut["id"]])[0]["clip_start_ms"] == 1500
    assert save(owner, w, dict(payload, group_ms=[1500, 2900]))["id"] == cut["id"]
    from fastapi import HTTPException
    for bad_range in [[-1, 1000], [3000, 4100], [3000, 3000], [0, 1500], "bad"]:
        with pytest.raises(HTTPException) as exc:
            save(owner, w, dict(payload, group_ms=bad_range))
        assert exc.value.status_code == 422
