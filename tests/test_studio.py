"""Studio route, authenticated preview mapping and byte-range regressions."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from perihelion.api import create_app
from perihelion.config import Settings
from perihelion.review_sessions import ReviewCreateRequest

SAMPLES = Path(__file__).resolve().parents[1] / "data" / "samples"
HEADERS = {"Authorization": "Bearer studio-test"}
CLIP = b"0123456789"


@pytest.fixture
def studio(tmp_path: Path) -> Iterator[tuple[TestClient, Path, dict]]:
    root = tmp_path / "动效库"
    media = root / "videos" / "中文 视频 #1" / "media"
    media.mkdir(parents=True)
    (media / "pain.mp4").write_bytes(CLIP)
    (media / "pain.jpg").write_bytes(b"poster")
    (media / "private.json").write_text("{}", encoding="utf-8")
    index = root / "整理" / "选型索引.json"
    index.parent.mkdir()
    raw = json.loads((SAMPLES / "fredtalk_dsphere.json").read_text(encoding="utf-8"))
    pain = next(row for row in raw["cards"] if row["id"] == "pain")
    entry = {
        "source_author": raw["source"]["author"],
        "card_id": pain["id"],
        "title": pain["title"],
        "preview": "videos/中文 视频 #1/media/pain.mp4",
        "poster": "videos/中文 视频 #1/media/pain.jpg",
    }
    index.write_text(json.dumps({"cards": [entry]}), encoding="utf-8")
    settings = Settings(
        db_path=tmp_path / "studio.db",
        samples_dir=SAMPLES,
        studio_media_root=root,
        api_token="studio-test",
        embed_api_key="",
        embed_dim=64,
    )
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/v1/cards/ingest", headers=HEADERS, json={}).status_code == 200
        yield client, index, entry


def test_studio_page_and_assets(studio: tuple[TestClient, Path, dict]) -> None:
    client, _, _ = studio
    response = client.get("/studio")
    assert response.status_code == 200
    assert "Motion Selection Studio" in response.text
    for name in ("studio.js", "studio.css"):
        assert "/studio-assets/" + name in response.text
        assert client.get("/studio-assets/" + name).status_code == 200


def test_studio_media_auth_and_range(studio: tuple[TestClient, Path, dict]) -> None:
    client, _, _ = studio
    cards = client.get("/api/v1/cards", headers=HEADERS).json()
    pain = next(card for card in cards if card["id"] == "pain")
    hook = next(card for card in cards if card["id"] == "hook")
    params = [("card_uid", pain["card_uid"]), ("card_uid", hook["card_uid"])]
    assert client.get("/api/v1/studio/media", params=params).status_code == 401
    response = client.get("/api/v1/studio/media", params=params, headers=HEADERS)
    assert response.status_code == 200
    hits = response.json()
    assert hits[hook["card_uid"]]["preview_url"] is None
    hit = hits[pain["card_uid"]]
    assert hit["source_author"] == "FredTalk"
    assert "%23" in hit["preview_url"]
    assert client.get(hit["preview_url"]).content == CLIP
    assert client.get(hit["poster_url"]).content == b"poster"
    response = client.get(hit["preview_url"], headers={"Range": "bytes=2-5"})
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert response.content == b"2345"
    assert client.get(hit["preview_url"], headers={"Range": "bytes=100-200"}).status_code == 416
    assert client.get(hit["preview_url"].replace("pain.mp4", "private.json")).status_code == 404


def test_studio_media_does_not_return_unsafe_paths(studio: tuple[TestClient, Path, dict]) -> None:
    client, index, entry = studio
    entry.update(preview="videos/../outside/media/pain.mp4", poster="https://example.com/a.jpg")
    index.write_text(json.dumps({"cards": [entry]}), encoding="utf-8")
    card = next(c for c in client.get("/api/v1/cards", headers=HEADERS).json() if c["id"] == "pain")
    uid = card["card_uid"]
    payload = client.get("/api/v1/studio/media", params={"card_uid": uid}, headers=HEADERS).json()
    assert payload[uid] == {"source_author": "FredTalk", "preview_url": None, "poster_url": None}


def _review_segment(index: int = 0, start: float = 0, end: float = 8.4) -> dict:
    return {
        "segment_index": index,
        "start": start,
        "end": end,
        "asr_text": "先肯定能力，再说明工作痛点。",
        "discourse_hint": "已有能力缩到左边，话锋转向真正的工作，右边补齐现实痛点",
        "discourse_tag": "pain",
    }


@pytest.mark.parametrize(
    ("segments", "message"),
    [
        ([_review_segment(end=2), _review_segment(start=2, end=3)], "segment_index 不可重复"),
        ([_review_segment(), _review_segment(1, 2, 3)], "不可重叠或倒序"),
        ([_review_segment(start=3, end=2)], "end 必须大于 start"),
    ],
)
def test_review_segment_input_validation(segments: list[dict], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        ReviewCreateRequest(title="校验", segments=segments)


def test_review_session_rest_media_and_session_only(studio: tuple[TestClient, Path, dict]) -> None:
    client, _, _ = studio
    payload = {"title": "两段口播", "segments": [_review_segment(end=25), _review_segment(1, 25, 36)]}
    assert client.post("/api/v1/sessions", json=payload).status_code == 401
    assert client.get("/api/v1/sessions/missing", headers=HEADERS).status_code == 404
    assert client.get("/studio?session=example").status_code == 200
    assert client.get("/studio-assets/review.js").status_code == 200
    created = client.post("/api/v1/sessions", json=payload, headers=HEADERS)
    assert created.status_code == 201
    path = "/api/v1/sessions/" + created.json()["session_id"]
    segments = client.get(path, headers=HEADERS).json()["segments"]
    media = next(c for c in segments[0]["candidates"] if c["card"]["id"] == "pain")
    assert media["card"]["duration"] == pytest.approx(8.4)
    assert media["duration_penalty"] == 0.0
    assert client.get(media["preview_url"], headers={"Range": "bytes=0-1"}).content == b"01"
    assert client.get(media["poster_url"]).status_code == 200
    some = [{"segment_index": 0, "final_card_uid": segments[0]["draft_card_uid"]}]
    assert client.post(path + "/finalize", headers=HEADERS, json={"selections": some}).status_code == 422
    assert client.patch(path, headers=HEADERS, json={
        "segment_index": 0, "selected_card_uid": "not-a-candidate",
    }).status_code == 422
    choices = [
        {"segment_index": segment["segment_index"], "final_card_uid": segment["draft_card_uid"]}
        for segment in segments
    ]
    choices[0]["adaptation_note"] = "只借用命令行逐行推进的样式"
    result = client.post(path + "/finalize", headers=HEADERS, json={
        "selections": choices, "session_only": True,
    }).json()
    assert result["status"] == "finalized"
    assert result["feedback"]["session_only"] is True
    assert result["feedback"]["kept_count"] == 2
    assert result["final_selection"][0]["adaptation_note"] == choices[0]["adaptation_note"]
    assert client.get(path, headers=HEADERS).json()["final_selection"] == result["final_selection"]
    assert client.post(path + "/finalize", headers=HEADERS, json={
        "selections": choices, "session_only": True,
    }).status_code == 200
    choices[0]["adaptation_note"] = "不同的改法"
    assert client.post(path + "/finalize", headers=HEADERS, json={
        "selections": choices, "session_only": True,
    }).status_code == 409
    store = client.app.state.engine.store
    assert all(arm.impressions == 0 for arm in store.get_bandit_arms(
        "pain", [choice["final_card_uid"] for choice in choices],
    ).values())


def test_retired_card_is_archived_and_cannot_be_reingested(
    studio: tuple[TestClient, Path, dict],
) -> None:
    client, _, _ = studio
    store = client.app.state.engine.store
    card = store.list_cards()[0]
    uid = card.card_uid
    count = store.count_cards()
    assert store.retire_card(uid, reason="用户移除")
    assert not store.retire_card(uid, reason="重试")
    assert store.get_card(uid) is None
    with store.connection() as conn:
        assert conn.execute("SELECT 1 FROM cards_vec WHERE card_uid = ?", (uid,)).fetchone() is None
        archived = conn.execute(
            "SELECT original_row_json, intent_vec, utterance_vec FROM retired_cards WHERE card_uid = ?",
            (uid,),
        ).fetchone()
    assert archived is not None
    assert json.loads(archived[0])["card_uid"] == uid
    assert len(archived[1]) == len(archived[2]) == store.embed_dim * 4
    assert client.post("/api/v1/cards/ingest", headers=HEADERS, json={}).status_code == 200
    assert store.count_cards() == count - 1
    assert not store.upsert_card_idempotent(
        card, author="FredTalk", content_hash="reprocessed",
        intent_vec=[0.0] * store.embed_dim, utterance_vec=[0.0] * store.embed_dim,
    )


def test_review_can_keep_the_first_stage_candidates(
    studio: tuple[TestClient, Path, dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = studio
    router = client.app.state.engine.router
    original = router.retrieve_stage1
    seen = []

    def record(query):
        seen.append(query.top_k)
        return original(query)

    def fail(*args, **kwargs):
        pytest.fail("Reranking must be skipped")

    monkeypatch.setattr(router, "retrieve_stage1", record)
    monkeypatch.setattr(router, "rerank_stage2", fail)
    result = client.post("/api/v1/sessions", headers=HEADERS, json={
        "title": "粗召回", "segments": [_review_segment()], "rerank": False,
    })
    assert result.status_code == 201
    assert seen == [10]


def test_review_finalize_rolls_back_feedback_on_session_write_failure(
    studio: tuple[TestClient, Path, dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = studio
    created = client.post("/api/v1/sessions", headers=HEADERS, json={
        "title": "回滚测试", "segments": [_review_segment()],
    })
    assert created.status_code == 201
    session_id = created.json()["session_id"]
    path = "/api/v1/sessions/" + session_id
    segment = client.get(path, headers=HEADERS).json()["segments"][0]
    old_uid = segment["draft_card_uid"]
    new_uid = segment["candidates"][1]["card"]["card_uid"]
    store = client.app.state.engine.store
    request = {"selections": [{"segment_index": 0, "final_card_uid": new_uid}]}

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "update_review_session", fail)
        with pytest.raises(RuntimeError, match="interrupted commit"):
            client.post(path + "/finalize", headers=HEADERS, json=request)

    assert client.get(path, headers=HEADERS).json()["status"] == "draft"
    assert not store.get_feedback_event(f"review_session_{session_id}")
    assert not store.find_relevant_memories([old_uid, new_uid])
    assert all(arm.impressions == 0 for arm in store.get_bandit_arms(
        "pain", [old_uid, new_uid],
    ).values())
    result = client.post(path + "/finalize", headers=HEADERS, json=request)
    assert result.status_code == 200
    assert result.json()["feedback"]["replaced_count"] == 1
