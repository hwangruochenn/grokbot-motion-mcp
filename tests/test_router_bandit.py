"""Day 3 & Day 4 tests: Two-stage hybrid retrieval, Contextual Bandit & disambiguation."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from perihelion.ingest import ingest_path
from perihelion.router import HybridRouter, RouteQuery
from perihelion.schemas import AsrSegment
from perihelion.store import EpisodicMemory, PerihelionStore

SAMPLE_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "fredtalk_dsphere.json"


@pytest.fixture()
def seeded_router(tmp_path: Path) -> HybridRouter:
    """Create an isolated SQLite store seeded with the FredTalk sample pack."""
    store = PerihelionStore(db_path=tmp_path / "router_test.db", embed_dim=64)
    ingest_path(SAMPLE_PATH, store)
    return HybridRouter(store=store)


def test_route_query_resolution_and_empty_guard() -> None:
    # 1. Auto-join ASR segments + auto-compute duration + fallback intent -> utterance
    q = RouteQuery(
        asr_segments=[
            AsrSegment(start=6.0, end=8.5, text="AI写代码改文档已经很强了"),
            AsrSegment(start=8.5, end=14.4, text="可你每天真正要干的活全在网页上"),
        ]
    )
    assert q.resolved_utterance_text() == "AI写代码改文档已经很强了 可你每天真正要干的活全在网页上"
    assert q.resolved_intent_text() == q.resolved_utterance_text()
    assert q.resolved_duration_sec() == pytest.approx(8.4)

    # 2. Explicit discourse_hint and duration_sec take precedence
    q_explicit = RouteQuery(
        asr_segments=[AsrSegment(start=0.0, end=3.0, text="测试台词")],
        discourse_hint="先肯定已有能力，再转向现实痛点",
        duration_sec=10.0,
    )
    assert q_explicit.resolved_intent_text() == "先肯定已有能力，再转向现实痛点"
    assert q_explicit.resolved_duration_sec() == pytest.approx(10.0)

    # 3. Completely empty query must raise ValueError
    q_empty = RouteQuery()
    with pytest.raises(ValueError, match="不能为空"):
        q_empty.resolved_intent_text()


def test_stage1_recalls_pain_card_on_cross_domain_query(seeded_router: HybridRouter) -> None:
    """Day 3 验收标准：跨领域口播（聊剪辑而非网页），凭修辞结构 + 转折语感稳定在 Top-3 召回 pain 卡。"""
    query = RouteQuery(
        asr_segments=[
            AsrSegment(start=10.0, end=12.8, text="AI自动加字幕切气口已经很强了"),
            AsrSegment(start=12.8, end=16.5, text="可是真正要做的是找素材对节奏调色"),
            AsrSegment(start=16.5, end=19.0, text="这些每天真正要干的活它还是够不着"),
        ],
        discourse_hint="先肯定已经解决的一两项能力，话锋转向真正的工作，右边补齐现实痛点对照",
        top_k=3,
    )

    hits = seeded_router.retrieve_stage1(query)
    assert len(hits) == 3

    # Scores must be sorted descending and match the white-box linear fusion formula
    scores = [h.semantic_score for h in hits]
    assert scores == sorted(scores, reverse=True)
    for h in hits:
        expected = 0.65 * h.intent_sim + 0.35 * h.utterance_sim
        assert h.semantic_score == pytest.approx(expected, abs=1e-5)
        assert h.final_score == pytest.approx(h.semantic_score, abs=1e-5)

    recalled_ids = [h.card.id for h in hits]
    assert "pain" in recalled_ids


def test_stage1_duration_hard_filter_with_inclusive_bounds(seeded_router: HybridRouter) -> None:
    """时长容差硬过滤验证：pain 卡时长为 8.4s，合法区间应为 [4.2s, 16.8s]。"""
    exact_pain_hint = "已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作"

    # Too short (2.0s < 0.5 * 8.4s = 4.2s) -> pain MUST be filtered out even with exact text
    short_hits = seeded_router.retrieve_stage1(
        RouteQuery(discourse_hint=exact_pain_hint, duration_sec=2.0, strict_duration_filter=True)
    )
    assert "pain" not in [h.card.id for h in short_hits]

    # Too long (25.0s > 2.0 * 8.4s = 16.8s) -> pain MUST be filtered out
    long_hits = seeded_router.retrieve_stage1(
        RouteQuery(discourse_hint=exact_pain_hint, duration_sec=25.0, strict_duration_filter=True)
    )
    assert "pain" not in [h.card.id for h in long_hits]

    # Exact boundary values (4.2s and 16.8s) -> pain MUST be kept (inclusive <=)
    low_bound_hits = seeded_router.retrieve_stage1(
        RouteQuery(discourse_hint=exact_pain_hint, duration_sec=4.2, strict_duration_filter=True)
    )
    high_bound_hits = seeded_router.retrieve_stage1(
        RouteQuery(discourse_hint=exact_pain_hint, duration_sec=16.8, strict_duration_filter=True)
    )
    assert "pain" in [h.card.id for h in low_bound_hits]
    assert "pain" in [h.card.id for h in high_bound_hits]


@pytest.mark.parametrize(
    ("duration", "expected_penalty"),
    [(25.0, 0.0), (2.1, 0.0), (33.6, 0.0), (1.05, 0.015), (67.2, 0.015)],
)
def test_soft_duration_keeps_semantic_match_and_penalizes_only_extremes(
    seeded_router: HybridRouter, duration: float, expected_penalty: float
) -> None:
    query = RouteQuery(
        discourse_hint="已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作",
        duration_sec=duration,
    )
    stage1 = seeded_router.retrieve_stage1(query)
    stage2 = seeded_router.rerank_stage2(stage1, query, use_bandit=False, use_memory=False)
    for matches in (stage1[:3], stage2):
        pain = next(hit for hit in matches if hit.card.id == "pain")
        assert pain.card.duration == pytest.approx(8.4)
        assert pain.duration_penalty == pytest.approx(expected_penalty)
        assert pain.final_score == pytest.approx(pain.semantic_score - expected_penalty)


def test_stage1_materials_prefilter_prevents_recall_collapse(seeded_router: HybridRouter) -> None:
    """Pre-filtering 防召回坍塌验证：
    查询文本明明最像 pain（需 4 个素材），但限制 max_materials=3, top_k=1 时：
    - 若错误写成 Post-filtering（先取 Top-1 得到 pain，再筛素材），结果会坍塌成空列表 []！
    - 正确的 SQL Pre-filtering 会先剔除 4 素材卡，在 <=3 素材的合法卡片中正常召回 Top-1。
    """
    hits = seeded_router.retrieve_stage1(
        RouteQuery(
            discourse_hint="已有能力缩到左边，右边补齐现实痛点",
            max_materials=3,
            top_k=3,
        )
    )
    assert len(hits) >= 1
    for h in hits:
        assert len(h.card.materials) <= 3
    assert "pain" not in [h.card.id for h in hits]


def test_stage1_hint_only_query_recalls_winner_selection_card(seeded_router: HybridRouter) -> None:
    """只传 discourse_hint 不传 ASR 时，utterance 通道自动回退，稳定召回 A 卡（多候选选一）。"""
    hits = seeded_router.retrieve_stage1(
        RouteQuery(
            discourse_hint="四个候选快速亮相，最后突出一个 揭晓最终选择",
            duration_sec=6.0,
            top_k=3,
        )
    )
    assert "A" in [h.card.id for h in hits]


# ======================================================================
# Day 4 验收单测：Beta 共轭更新、Thompson Sampling 重排、多样性惩罚、易混辨析注入
# ======================================================================


def test_store_bandit_conjugate_posterior_updates(seeded_router: HybridRouter) -> None:
    """验证冷启动乐观先验 Beta(2, 1) 与正负反馈共轭后验增量更新、场景上下文隔离。"""
    store = seeded_router.store
    cards = {c.id: c.card_uid for c in store.list_cards()}
    a_uid = cards["A"]
    parts_uid = cards["parts"]

    # 1. Cold-start prior: Beta(2.0, 1.0), mean = 2/3
    initial = store.get_bandit_arms("list_compare", [a_uid, parts_uid])
    assert initial[a_uid].alpha == pytest.approx(2.0)
    assert initial[a_uid].beta == pytest.approx(1.0)
    assert initial[a_uid].mean == pytest.approx(2.0 / 3.0)

    # 2. Positive Kept signal (+1.0 alpha) on A; negative Replaced signal (+1.5 beta) on parts
    updated_a = store.update_bandit_arm(
        "list_compare", a_uid, delta_alpha=1.0, impressions_inc=1, accepts_inc=1
    )
    updated_parts = store.update_bandit_arm(
        "list_compare", parts_uid, delta_beta=1.5, impressions_inc=1, accepts_inc=0
    )
    assert (updated_a.alpha, updated_a.beta) == pytest.approx((3.0, 1.0))
    assert updated_a.mean == pytest.approx(0.75)
    assert (updated_parts.alpha, updated_parts.beta) == pytest.approx((2.0, 2.5))
    assert updated_parts.mean == pytest.approx(2.0 / 4.5)

    # 3. Different discourse_tag stays isolated at cold-start prior
    other_ctx = store.get_bandit_arms("opening_hook", [a_uid])
    assert (other_ctx[a_uid].alpha, other_ctx[a_uid].beta) == pytest.approx((2.0, 1.0))


def test_stage2_bandit_reranks_preferred_card_with_seeded_thompson_sampling(
    seeded_router: HybridRouter,
) -> None:
    """验证正负反馈积累后，Stage 2 Bandit 能将创作者偏好的卡片排到被拒卡片之前，且满足白盒线性公式。"""
    store = seeded_router.store
    router = HybridRouter(store=store, rng=np.random.default_rng(42))

    query = RouteQuery(
        discourse_hint="并列展示多个模块候选，整理成结构化结论",
        discourse_tag="multi_item",
        top_k=10,
        final_top_k=5,
    )
    baseline = router.retrieve_stage1(query)
    first_card = baseline[0].card
    second_card = baseline[1].card

    # Simulate creator repeatedly replacing first_card with second_card in "multi_item" context
    store.update_bandit_arm("multi_item", first_card.card_uid, delta_beta=15.0)
    store.update_bandit_arm("multi_item", second_card.card_uid, delta_alpha=15.0, accepts_inc=10)

    # Check both greedy posterior mean (explore=False) and seeded Thompson Sampling (explore=True)
    for explore_flag in (False, True):
        reranked = router.route(query, explore=explore_flag)
        assert len(reranked) == 5
        scores = [c.final_score for c in reranked]
        assert scores == sorted(scores, reverse=True)

        for c in reranked:
            assert c.bandit_theta is not None
            expected = 0.75 * c.semantic_score + 0.25 * c.bandit_theta - c.recency_penalty
            assert c.final_score == pytest.approx(expected, abs=1e-6)

        rank_ids = [c.card.card_uid for c in reranked]
        assert rank_ids[0] == second_card.card_uid
        if first_card.card_uid in rank_ids:
            assert rank_ids.index(second_card.card_uid) < rank_ids.index(first_card.card_uid)


def test_stage2_recency_penalty_suppresses_consecutive_repeats(
    seeded_router: HybridRouter,
) -> None:
    """验证同视频连续选卡多样性惩罚：紧邻上一段双倍惩罚 (0.30)，更早段落单倍惩罚 (0.15)，支持 id 与 card_uid。"""
    router = HybridRouter(store=seeded_router.store, repeat_penalty=0.15, rng=np.random.default_rng(7))
    pain_uid = next(c.card_uid for c in router.store.list_cards() if c.id == "pain")

    base_hits = router.route(
        RouteQuery(
            discourse_hint="已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作",
            final_top_k=5,
        ),
        explore=False,
    )
    assert base_hits[0].card.id == "pain"
    assert base_hits[0].recency_penalty == pytest.approx(0.0)

    # Case 1: Immediately preceding segment used "pain" -> 2 * 0.15 = 0.30 penalty, demoted from #1
    top3_adj = router.route(
        RouteQuery(
            discourse_hint="已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作",
            used_card_ids=["hook", "pain"],
            final_top_k=3,
        ),
        explore=False,
    )
    assert top3_adj[0].card.id != "pain"

    adj_all = router.route(
        RouteQuery(
            discourse_hint="已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作",
            used_card_ids=["hook", "pain"],
            top_k=19,
            final_top_k=19,
        ),
        explore=False,
    )
    pain_adj = next(h for h in adj_all if h.card.id == "pain")
    assert pain_adj.recency_penalty == pytest.approx(0.30)

    # Case 2: Used earlier (not last) via full card_uid -> 1 * 0.15 = 0.15 penalty
    earlier_all = router.route(
        RouteQuery(
            discourse_hint="已有能力缩到左边，右边补齐现实痛点 话锋转向真正的工作",
            used_card_ids=[pain_uid, "hook"],
            top_k=19,
            final_top_k=19,
        ),
        explore=False,
    )
    pain_earlier = next(h for h in earlier_all if h.card.id == "pain")
    assert pain_earlier.recency_penalty == pytest.approx(0.15)
    assert pain_adj.final_score < pain_earlier.final_score < base_hits[0].final_score


def test_stage2_disambiguation_injected_only_when_confusable_pair_cooccurs(
    seeded_router: HybridRouter,
) -> None:
    """验证动态辨析注入：
    1. 当易混对 (A vs parts) 同时出现在 Top-K 时，两张卡均自动注入对比辨析规则；
    2. 当只有单张卡进入 Top-1 时，不误注入成对辨析规则，但保留该卡最近 1 条 edit_diff 纠错提示；
    3. active=False 的失效规则绝不注入。
    """
    store = seeded_router.store
    cards = {c.id: c.card_uid for c in store.list_cards()}
    a_uid = cards["A"]
    parts_uid = cards["parts"]

    store.upsert_memory(
        EpisodicMemory(
            mem_id="disamb_A_vs_parts",
            mem_type="disambiguation",
            trigger_text="连续报出四五个名词或模块",
            rejected_card_uid=a_uid,
            chosen_card_uid=parts_uid,
            rule_note="辨析[A vs parts]：A用于多候选淘汰选一，parts用于多模块拼装成完整系统",
            active=True,
            created_at="2026-12-06T10:00:00+00:00",
        )
    )
    store.upsert_memory(
        EpisodicMemory(
            mem_id="inactive_rule",
            mem_type="disambiguation",
            trigger_text="废弃规则",
            rejected_card_uid=a_uid,
            chosen_card_uid=parts_uid,
            rule_note="不应出现的废弃规则",
            active=False,
            created_at="2026-12-06T11:00:00+00:00",
        )
    )
    store.upsert_memory(
        EpisodicMemory(
            mem_id="diff_old",
            mem_type="edit_diff",
            trigger_text="旧案例",
            rejected_card_uid=a_uid,
            chosen_card_uid=parts_uid,
            rule_note="旧纠错记录：不应重复塞入",
            active=True,
            created_at="2026-12-05T08:00:00+00:00",
        )
    )
    store.upsert_memory(
        EpisodicMemory(
            mem_id="diff_latest",
            mem_type="edit_diff",
            trigger_text="讲五个核心组件共同组成架构",
            rejected_card_uid=a_uid,
            chosen_card_uid=parts_uid,
            rule_note="近期错题：讲组件构成整体时勿选A卡，应选parts卡",
            active=True,
            created_at="2026-12-06T12:00:00+00:00",
        )
    )

    # Case 1: Both A and parts co-occur in Top-K -> pair disambiguation + latest 1 edit_diff on A
    co_hits = seeded_router.route(
        RouteQuery(
            discourse_hint="四个候选快速亮相突出一个 五个模块依次装进一个容器",
            top_k=15,
            final_top_k=6,
        ),
        explore=False,
    )
    by_id = {h.card.id: h for h in co_hits}
    assert "A" in by_id and "parts" in by_id
    assert by_id["parts"].disambiguation_note == (
        "辨析[A vs parts]：A用于多候选淘汰选一，parts用于多模块拼装成完整系统"
    )
    assert by_id["A"].disambiguation_note is not None
    assert "辨析[A vs parts]" in by_id["A"].disambiguation_note
    assert "近期错题" in by_id["A"].disambiguation_note
    assert "旧纠错记录" not in by_id["A"].disambiguation_note
    assert "不应出现的废弃规则" not in by_id["A"].disambiguation_note

    # Case 2: Only A in Top-1 -> pairwise rule NOT injected, only A's latest edit_diff remains
    solo_hits = seeded_router.route(
        RouteQuery(
            discourse_hint="四个候选快速亮相，最后突出一个",
            top_k=5,
            final_top_k=1,
        ),
        explore=False,
    )
    assert len(solo_hits) == 1 and solo_hits[0].card.id == "A"
    assert solo_hits[0].disambiguation_note == "近期错题：讲组件构成整体时勿选A卡，应选parts卡"
