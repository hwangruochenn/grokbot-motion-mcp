import sqlite3

import pytest

from perihelion.projects.card_enrichment import (
    ReviewedCard,
    SourceCard,
    build_dataset,
    read_cards,
)
from perihelion.schemas import ActionBeat, ChoreographyCard


def _source(raw_id, video_hash, timings=(0.5, 1.4, 2.1)):
    actions = ["出现三个轮廓", "第二项提亮并放大", "其余对象保持"]
    return SourceCard(
        author="creator",
        video_hash=video_hash,
        content_hash=f"hash-{raw_id}",
        card=ChoreographyCard(
            card_uid=f"creator:{video_hash}:{raw_id}",
            id=raw_id,
            title="原卡标题",
            intent="原卡意图",
            start=70,
            end=74,
            actions=[
                ActionBeat(source_sec=70 + at, clip_sec=at, cue="原锚点", action=action)
                for at, action in zip(timings, actions, strict=True)
            ],
        ),
    )


def _review(source):
    return ReviewedCard.model_validate(
        {
            "card_uid": source.card.card_uid,
            "content_hash": source.content_hash,
            "annotation": {
                "action_sequence": [{"action_numbers": [1, 2, 3], "text": "并列提示与单项聚焦"}],
                "object_relations": [],
                "exit_state": {"action_numbers": [2, 3], "text": "突出项与其余对象同在"},
                "reusable_intervals": [
                    {
                        "action_numbers": [2],
                        "text": "单项提亮",
                        "entry_state": "多项同屏",
                        "exit_state": "一项突出",
                    }
                ],
                "pending_verification": [],
            },
        }
    )


def test_sample_covers_different_sources_and_preserves_evidence():
    cards = [_source("x", "first"), _source("y", "first"), _source("z", "other")]
    result = build_dataset(cards, 2, [])
    assert result == build_dataset(cards[::-1], 2, [])
    assert {row["source_video_hash"] for row in result["cards"]} == {"first", "other"}
    assert result["count_by_status"] == {"needs_review": 2}
    row = result["cards"][0]
    assert row["original_actions"][1]["action"] == "第二项提亮并放大"
    assert row["reusable_intervals"][0]["action_numbers"] == [2]
    assert row["reusable_intervals"][0]["clip_end_sec"] == 2.1


def test_review_checks_source_version_and_simultaneous_action_boundaries():
    card = _source("x", "first")
    review = _review(card)
    row = build_dataset([card], 1, [review])["cards"][0]
    assert row["status"] == "card_text_annotated"
    assert row["reusable_intervals"][0]["source_start_sec"] == 71.4
    stale = review.model_copy(update={"content_hash": "old"})
    with pytest.raises(ValueError, match="source has changed"):
        build_dataset([card], 1, [stale])

    simultaneous = _source("x", "first", timings=(0.5, 1.4, 1.4))
    draft = build_dataset([simultaneous], 1, [])["cards"][0]
    assert draft["reusable_intervals"] == []
    with pytest.raises(ValueError, match="sharing a boundary"):
        build_dataset([simultaneous], 1, [_review(simultaneous)])


def test_readonly_source_does_not_create_missing_database(tmp_path):
    missing = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        read_cards(missing)
    assert not missing.exists()
