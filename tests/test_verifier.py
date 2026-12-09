"""Day 5 tests: Deterministic sub-beat choreography verifier."""

from __future__ import annotations

from pathlib import Path

import pytest

from perihelion.ingest import ingest_path
from perihelion.schemas import AsrSegment, PlannedBeat, PlannedCard
from perihelion.store import PerihelionStore
from perihelion.verifier import (
    SubBeatVerifier,
    find_nearest_asr_anchor,
    find_overlapping_card_pairs,
)

SAMPLE_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "fredtalk_dsphere.json"


@pytest.fixture()
def seeded_verifier(tmp_path: Path) -> SubBeatVerifier:
    store = PerihelionStore(db_path=tmp_path / "verifier_test.db", embed_dim=64)
    ingest_path(SAMPLE_PATH, store)
    return SubBeatVerifier(store=store, max_asr_snap_sec=0.8)


@pytest.fixture()
def sample_asr() -> list[AsrSegment]:
    return [
        AsrSegment(start=0.0, end=2.64, text="我敢说你学AI学到一定阶段"),
        AsrSegment(start=2.64, end=4.34, text="一定会卡在一件事情上"),
        AsrSegment(start=4.34, end=6.08, text="让AI帮你操作网页"),
        AsrSegment(start=6.08, end=8.58, text="AI写代码改文档已经很强了"),
        AsrSegment(start=8.58, end=10.2, text="可你每天真正要干的活"),
        AsrSegment(start=10.2, end=13.3, text="发视频回评论进后台全在网页上"),
        AsrSegment(start=13.3, end=14.7, text="它就是够不着"),
    ]


def test_find_nearest_asr_anchor_binary_search() -> None:
    """验证 bisect_left 二分查找在左越界、右越界、中间偏左/偏右时的精确最近邻结果。"""
    anchors = [0.0, 2.64, 4.34, 6.08, 10.2]
    assert find_nearest_asr_anchor(0.0, anchors) == pytest.approx(0.0)
    assert find_nearest_asr_anchor(0.3, anchors) == pytest.approx(0.0)
    assert find_nearest_asr_anchor(2.5, anchors) == pytest.approx(2.64)
    assert find_nearest_asr_anchor(3.6, anchors) == pytest.approx(4.34)
    assert find_nearest_asr_anchor(15.0, anchors) == pytest.approx(10.2)


def test_find_overlapping_card_pairs_touching_vs_overlapping() -> None:
    """首尾刚好相接 [0, 6.3] + [6.3, 14.7] 合法无重叠；乱序传入的交叠区间必须被检出原始下标。"""
    touching = [
        PlannedCard(card_uid="c1", start=0.0, end=6.3),
        PlannedCard(card_uid="c2", start=6.3, end=14.7),
    ]
    assert find_overlapping_card_pairs(touching) == []

    # Deliberately pass unsorted cards: index 1 [0, 6.5] overlaps index 0 [6.0, 12.0]
    unsorted_overlapping = [
        PlannedCard(card_uid="pain", start=6.0, end=12.0),
        PlannedCard(card_uid="hook", start=0.0, end=6.5),
    ]
    assert find_overlapping_card_pairs(unsorted_overlapping) == [(1, 0)]


def test_valid_choreography_plan_passes_cleanly(
    seeded_verifier: SubBeatVerifier,
    sample_asr: list[AsrSegment],
) -> None:
    """对齐真实 FredTalk 样本的合法编排计划应 passed=True 且零违规。"""
    cards_by_id = {c.id: c for c in seeded_verifier.store.list_cards()}  # type: ignore[union-attr]
    hook = cards_by_id["hook"]
    pain = cards_by_id["pain"]

    plan = [
        PlannedCard(
            card_uid=hook.card_uid,
            discourse_tag="hook",
            start=0.0,
            end=6.08,
            materials=["界面缩略图", "三句递进短标题", "紫色强调色"],
            beats=[
                PlannedBeat(cue="说出学习阶段", trigger_sec=0.2),
                PlannedBeat(cue="点出卡点", trigger_sec=2.8),
                PlannedBeat(cue="说出具体任务", trigger_sec=4.6),
            ],
        ),
        PlannedCard(
            card_uid=pain.card_uid,
            discourse_tag="pain",
            start=6.08,
            end=14.7,
            materials=["代码文档卡", "网页后台截图", "短标签", "对勾标记"],
            beats=[
                PlannedBeat(cue="列出已有能力", trigger_sec=6.3),
                PlannedBeat(cue="话锋转向真正的工作", trigger_sec=8.8),
                PlannedBeat(cue="连续举具体任务", trigger_sec=10.5),
                PlannedBeat(cue="强调够不着", trigger_sec=13.6),
            ],
        ),
    ]

    result = seeded_verifier.verify(plan, sample_asr)
    assert result.passed is True
    assert result.violations == []


def test_dirty_choreography_plan_catches_all_violations_with_repair_hints(
    seeded_verifier: SubBeatVerifier,
    sample_asr: list[AsrSegment],
) -> None:
    """Day 5 验收标准：构造重叠、越界、逆序子节拍、切在半句话中间、缺素材、假 ID 的脏编排，100% 拦截并给出修复提示。"""
    cards_by_id = {c.id: c for c in seeded_verifier.store.list_cards()}  # type: ignore[union-attr]
    pain = cards_by_id["pain"]  # requires 4 materials

    dirty_plan = [
        PlannedCard(
            card_uid=pain.card_uid,
            start=6.0,
            end=16.5,  # > sample_asr max end (14.7s) -> interval_bounds
            materials=["只给了1个素材"],  # needs 4 -> material_slots
            beats=[
                PlannedBeat(cue="动作1_句中乱切", trigger_sec=11.8),  # nearest ASR start 10.2 (delta 1.6 > 0.8) -> asr_anchor_snap
                PlannedBeat(cue="动作2_时间倒流", trigger_sec=8.7),  # < 11.8 -> subbeat_monotonic
                PlannedBeat(cue="动作3_跑出卡片外", trigger_sec=17.2),  # > 16.5 -> subbeat_bounds
            ],
        ),
        PlannedCard(
            card_uid="FredTalk:fakehash:nonexistent",  # -> unknown_card
            start=12.0,  # < 16.5 -> interval_overlap with card #0
            end=14.5,
            materials=[],
            beats=[],
        ),
    ]

    result = seeded_verifier.verify(dirty_plan, sample_asr)
    assert result.passed is False

    hit_rules = {v.rule for v in result.violations}
    assert hit_rules == {
        "interval_overlap",
        "interval_bounds",
        "material_slots",
        "asr_anchor_snap",
        "subbeat_monotonic",
        "subbeat_bounds",
        "unknown_card",
    }
    for v in result.violations:
        assert v.suggested_fix.strip() != ""
