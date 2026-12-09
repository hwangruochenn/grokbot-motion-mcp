"""Day 1 tests: Pydantic v2 data contracts, real sample parsing, and validator guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from perihelion.config import Settings, get_settings
from perihelion.ingest import HashingTextEmbedder, ingest_path
from perihelion.schemas import ChoreographyCard, ExtractedCardPack
from perihelion.store import PerihelionStore, pack_vector

SAMPLE_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "fredtalk_dsphere.json"


def test_parse_real_fredtalk_sample_pack() -> None:
    raw = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    pack = ExtractedCardPack.model_validate(raw)

    assert pack.source.author == "FredTalk"
    assert len(pack.cards) == 19

    cards = pack.materialize_cards()
    assert len({c.card_uid for c in cards}) == 19

    pain = next(c for c in cards if c.id == "pain")
    assert pain.card_uid.startswith("FredTalk:")
    assert pain.card_uid.endswith(":pain")
    assert pain.duration == pytest.approx(8.4)
    assert len(pain.materials) == 4
    assert "话锋转向真正的工作" in pain.cue_chain

    # Verify computed fields are included in JSON/dict serialization
    dumped = pain.model_dump()
    assert dumped["duration"] == pytest.approx(8.4)
    assert " -> " in dumped["cue_chain"]


def test_reject_non_monotonic_clip_sec() -> None:
    raw = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    dirty_card = raw["cards"][1]  # pain
    # Deliberately swap two beats so clip_sec is out of order (3.5 before 1.2)
    dirty_card["actions"][1], dirty_card["actions"][2] = (
        dirty_card["actions"][2],
        dirty_card["actions"][1],
    )

    with pytest.raises(ValidationError, match="clip_sec 必须非递减"):
        ChoreographyCard.model_validate(dirty_card)


def test_reject_invalid_duration_and_overflow_beat() -> None:
    raw = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    dirty_card = dict(raw["cards"][0])
    dirty_card["start"] = 10.0
    dirty_card["end"] = 5.0

    with pytest.raises(ValidationError, match="必须严格大于"):
        ChoreographyCard.model_validate(dirty_card)

    overflow_card = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))["cards"][0]
    overflow_card["actions"][-1]["clip_sec"] = 99.0
    with pytest.raises(ValidationError, match="超出卡片时长"):
        ChoreographyCard.model_validate(overflow_card)


def test_settings_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    get_settings.cache_clear()
    monkeypatch.setenv("PERIHELION_API_TOKEN", "secret-123")
    monkeypatch.setenv("PERIHELION_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("PERIHELION_EMBED_DIM", raising=False)

    cfg = Settings(_env_file=None)
    assert cfg.api_token == "secret-123"
    assert cfg.db_path == tmp_path / "test.db"
    assert cfg.embed_dim == 64


def test_store_schema_wal_and_idempotent_ingest(tmp_path: Path) -> None:
    db_path = tmp_path / "perihelion_test.db"
    store = PerihelionStore(db_path=db_path, embed_dim=64)

    assert store.journal_mode() == "wal"
    tables = store.list_tables()
    for required in (
        "cards",
        "cards_vec",
        "bandit_arms",
        "episodic_memories",
        "memories_vec",
        "eval_runs",
    ):
        assert required in tables

    first = ingest_path(SAMPLE_PATH, store)
    assert first.files_processed == 1
    assert first.inserted == 19
    assert first.skipped == 0
    assert first.total_cards == 19

    # Running ingest a second time must skip every card with zero duplicates
    second = ingest_path(SAMPLE_PATH, store)
    assert second.inserted == 0
    assert second.skipped == 19
    assert second.total_cards == 19

    # Verify sqlite-vec dual-channel cosine distance query works end-to-end
    emb = HashingTextEmbedder(dim=64)
    q_vec = pack_vector(emb.embed("已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作"))
    with store.connection() as conn:
        rows = conn.execute(
            """
            SELECT c.raw_id, vec_distance_cosine(v.intent_vec, ?) AS dist
            FROM cards_vec v
            JOIN cards c ON c.card_uid = v.card_uid
            ORDER BY dist ASC
            LIMIT 3
            """,
            (q_vec,),
        ).fetchall()
    top_ids = [row["raw_id"] for row in rows]
    assert "pain" in top_ids


def test_ingest_updates_modified_card_atomically(tmp_path: Path) -> None:
    db_path = tmp_path / "update_test.db"
    store = PerihelionStore(db_path=db_path, embed_dim=64)

    sample_copy = tmp_path / "sample.json"
    raw = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    sample_copy.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    first = ingest_path(sample_copy, store)
    assert first.inserted == 19

    # Modify one card's title and re-ingest: only that 1 card should update
    raw["cards"][0]["title"] = "更新后的三句悬念开场"
    sample_copy.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    second = ingest_path(sample_copy, store)
    assert second.inserted == 1
    assert second.skipped == 18
    assert store.count_cards() == 19

    hook = next(c for c in store.list_cards() if c.id == "hook")
    assert hook.title == "更新后的三句悬念开场"
