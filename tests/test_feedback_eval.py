"""Day 8–10 tests: Implicit Diff Feedback, Leakage-Free Ablation Eval, RSI Gatekeeper & Verifier Anti-Gaming."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from perihelion.config import Settings
from perihelion.eval_runner import (
    build_eval_dataset,
    evaluate_variant_async,
    main,
    run_ablation_suite,
    run_rsi_cycle,
    split_videos_deterministically,
)
from perihelion.feedback import FeedbackDiffRequest, FeedbackLearner
from perihelion.ingest import ingest_path
from perihelion.router import HybridRouter, RouteQuery
from perihelion.schemas import AsrSegment, ExtractedCardPack, PlannedBeat, PlannedCard, SourceMeta
from perihelion.store import PerihelionStore
from perihelion.verifier import SubBeatVerifier

SAMPLE_PATH = Path(__file__).resolve().parents[1] / "data" / "samples" / "fredtalk_dsphere.json"


@pytest.fixture()
def seeded_store(tmp_path: Path) -> PerihelionStore:
    store = PerihelionStore(db_path=tmp_path / "feedback_eval.db", embed_dim=64)
    ingest_path(SAMPLE_PATH, store)
    return store


def test_feedback_diff_signals_idempotency_session_only_and_missing_material(
    seeded_store: PerihelionStore,
) -> None:
    """验证 Day 8 四级信号、human_edit_rate(含tweaked) vs card_replace_rate、幂等重放、session_only 与缺素材保护。"""
    learner = FeedbackLearner(store=seeded_store)
    cards = {c.id: c.card_uid for c in seeded_store.list_cards()}

    draft = [
        PlannedCard(
            card_uid=cards["hook"],
            discourse_tag="hook",
            start=0.0,
            end=6.2,
            beats=[PlannedBeat(cue="开场", trigger_sec=0.5)],
        ),
        PlannedCard(
            card_uid=cards["parts"],
            discourse_tag="composition",
            start=22.8,
            end=31.8,
            beats=[PlannedBeat(cue="部件", trigger_sec=26.5)],
        ),
        PlannedCard(
            card_uid=cards["ending"],
            discourse_tag="summary",
            start=31.8,
            end=36.0,
        ),
        PlannedCard(
            card_uid=cards["prior"],
            discourse_tag="contrast",
            start=36.0,
            end=40.0,
        ),
    ]
    final = [
        # 1. kept
        PlannedCard(
            card_uid=cards["hook"],
            discourse_tag="hook",
            start=0.0,
            end=6.2,
            beats=[PlannedBeat(cue="开场", trigger_sec=0.5)],
        ),
        # 2. tweaked (+1.8s shift on beat)
        PlannedCard(
            card_uid=cards["parts"],
            discourse_tag="composition",
            start=22.8,
            end=31.8,
            beats=[PlannedBeat(cue="部件", trigger_sec=28.3)],
        ),
        # 3. replaced (ending -> kit)
        PlannedCard(
            card_uid=cards["kit"],
            discourse_tag="summary",
            start=31.8,
            end=36.0,
        ),
        # 4. prior deleted
    ]
    asr = [AsrSegment(start=31.8, end=36.0, text="少装任何一块它都只是一个静态文件夹")]

    # Case A: session_only=True must NOT mutate Bandit arms or episodic_memories
    res_session = learner.process_diff(
        FeedbackDiffRequest(
            event_id="evt-session-1",
            draft_cards=draft,
            final_cards=final,
            asr_segments=asr,
            session_only=True,
        )
    )
    assert res_session.kept_count == 1
    assert res_session.tweaked_count == 1
    assert res_session.replaced_count == 1
    assert res_session.deleted_count == 1
    assert res_session.card_replace_rate == pytest.approx(0.50)  # (1+1)/4
    assert res_session.human_edit_rate == pytest.approx(0.75)  # (1+1+1)/4
    assert res_session.created_memory_ids == []
    arms_before = seeded_store.get_bandit_arms("summary", [cards["ending"], cards["kit"]])
    assert arms_before[cards["ending"]].beta == pytest.approx(1.0)

    # Case B: missing_material replacement must NOT penalize old card beta or write negative rule
    res_shortage = learner.process_diff(
        FeedbackDiffRequest(
            event_id="evt-shortage-1",
            draft_cards=[draft[2]],
            final_cards=[final[2]],
            edit_reason="missing_material",
        )
    )
    assert res_shortage.replaced_count == 1
    assert res_shortage.created_memory_ids == []
    arms_shortage = seeded_store.get_bandit_arms("summary", [cards["ending"], cards["kit"]])
    assert arms_shortage[cards["ending"]].beta == pytest.approx(1.0)
    assert arms_shortage[cards["kit"]].alpha == pytest.approx(2.5)

    # Case C: Normal style_preference writes Bandit alpha/beta AND memories_vec entry + idempotent replay
    res_live = learner.process_diff(
        FeedbackDiffRequest(
            event_id="evt-live-1",
            draft_cards=draft,
            final_cards=final,
            asr_segments=asr,
        )
    )
    assert res_live.idempotent_replay is False
    assert len(res_live.created_memory_ids) == 1

    replay = learner.process_diff(
        FeedbackDiffRequest(event_id="evt-live-1", draft_cards=draft, final_cards=final)
    )
    assert replay.idempotent_replay is True
    arms_after = seeded_store.get_bandit_arms("summary", [cards["ending"], cards["kit"]])
    assert arms_after[cards["ending"]].beta == pytest.approx(2.5)
    assert arms_after[cards["kit"]].alpha == pytest.approx(4.0)

    # Verify memory_bonus actively participates in Stage 2 ranking!
    router = HybridRouter(store=seeded_store)
    q = RouteQuery(
        asr_text="少装任何一块它都只是一个静态文件夹",
        discourse_hint="结尾一句话结论",
        discourse_tag="summary",
        top_k=19,
        final_top_k=19,
    )
    hits_with_mem = {h.card.card_uid: h for h in router.route(q, explore=False, use_memory=True)}
    hits_no_mem = {h.card.card_uid: h for h in router.route(q, explore=False, use_memory=False)}
    assert hits_with_mem[cards["kit"]].memory_bonus > 0.0
    assert hits_with_mem[cards["ending"]].memory_bonus < 0.0
    assert hits_no_mem[cards["kit"]].memory_bonus == pytest.approx(0.0)


def test_verifier_prevents_subbeat_bunching_and_allows_intra_sentence_enumeration(
    seeded_store: PerihelionStore,
) -> None:
    """验证首轮真机发现的 Verifier Gaming 修复：拦截 0.8s 挤压刷分，放行已锚定长句内均匀列举。"""
    verifier = SubBeatVerifier(store=seeded_store)
    parts = next(c for c in seeded_store.list_cards() if c.id == "parts")
    asr = [
        AsrSegment(start=22.8, end=26.5, text="要让这套系统稳定运转其实是由五个部件拼进同一个闭环里的"),
        AsrSegment(start=26.5, end=31.8, text="采集入口双路索引重排路由硬校验器还有导出反馈缺一不可"),
    ]

    # 1. Grokbot's reward-hacked squished plan (all last 3 beats crammed into 26.5-27.3s) -> caught!
    squished = PlannedCard(
        card_uid=parts.card_uid,
        start=22.8,
        end=31.8,
        materials=["整体名", "五部件名", "五占位格"],
        beats=[
            PlannedBeat(cue="交代整体", trigger_sec=22.8),
            PlannedBeat(cue="五样装一起", trigger_sec=23.5),
            PlannedBeat(cue="开始念", trigger_sec=26.5),
            PlannedBeat(cue="继续报", trigger_sec=26.9),
            PlannedBeat(cue="列举完毕", trigger_sec=27.3),
        ],
    )
    res_bad = verifier.verify([squished], asr)
    assert res_bad.passed is False
    assert any(v.rule == "subbeat_bunching" for v in res_bad.violations)

    # 2. Properly spread intra-sentence enumeration across [26.5, 30.6] -> passes cleanly!
    spread = squished.model_copy(
        update={
            "beats": [
                PlannedBeat(cue="交代整体", trigger_sec=22.8),
                PlannedBeat(cue="五样装一起", trigger_sec=23.5),
                PlannedBeat(cue="开始念", trigger_sec=26.5),
                PlannedBeat(cue="继续报", trigger_sec=28.4),
                PlannedBeat(cue="列举完毕", trigger_sec=30.4),
            ]
        }
    )
    res_good = verifier.verify([spread], asr)
    assert res_good.passed is True
    assert res_good.violations == []


async def test_cross_video_ablation_and_rsi_gatekeeper_prevent_leakage(tmp_path: Path) -> None:
    """验证 Day 9 & Day 10：同源视频硬隔离、单因素消融与 Dev/Val/Test 视频级分组门禁。"""
    pack_base = ExtractedCardPack.model_validate_json(SAMPLE_PATH.read_text(encoding="utf-8"))
    ds_dir = tmp_path / "packs"
    ds_dir.mkdir()

    # Synthesize 5 distinct video packs so dev/val/test video-level splits are all populated
    for idx in range(5):
        cloned = ExtractedCardPack(
            source=SourceMeta(
                author="Creator",
                file=f"video_{idx}.mp4",
                title=f"Episode_{idx}",
            ),
            cards=pack_base.cards[:4],
        )
        (ds_dir / f"ep_{idx}.json").write_text(
            cloned.model_dump_json(indent=2),
            encoding="utf-8",
        )

    store = PerihelionStore(db_path=tmp_path / "eval.db", embed_dim=64)
    ingest_path(ds_dir, store)

    samples, ds_hash, split_map = build_eval_dataset(ds_dir)
    assert len(ds_hash) == 12
    assert set(split_map.values()) == {"dev", "val", "test"}
    assert split_videos_deterministically(list(split_map.keys())) == split_map

    # Verify cross_video strictly excludes cards from the sample's own video_hash
    _, preds = await evaluate_variant_async(
        store,
        samples[:4],
        variant="leak_check",
        task_mode="cross_video",
        concurrency=4,
    )
    for outcome in preds:
        assert all(
            not hit.card.card_uid.startswith(outcome.sample.source_prefix)
            for hit in [*outcome.stage1, *outcome.final]
        )

    ablations = await run_ablation_suite(store, samples[:8], task_mode="cross_video", concurrency=4)
    assert len(ablations) == 6
    assert [a.variant for a in ablations] == [
        "B0_utterance_only",
        "B1_intent_only",
        "M1_old_baseline",
        "M2_soft_dur_only",
        "M3_low_struct_only",
        "M4_both_fixed",
    ]

    rsi = await run_rsi_cycle(
        store,
        samples,
        split_map,
        dataset_hash=ds_hash,
        policy_version="rsi-test-v1",
        min_support=1,
        concurrency=4,
    )
    assert rsi.dev_videos == 3
    assert rsi.val_videos == 1
    assert rsi.test_videos == 1
    ledger = store.list_eval_runs(limit=5)
    assert len(ledger) == 1
    assert ledger[0].policy_version == "rsi-test-v1"


def test_day_one_cli_measures_long_cross_video_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ExtractedCardPack.model_validate_json(SAMPLE_PATH.read_text(encoding="utf-8"))
    pain = next(card for card in base.cards if card.id == "pain")
    sources = [SourceMeta(author="Creator", file=f"video_{i}.mp4") for i in range(3)]
    splits = split_videos_deterministically([source.video_hash for source in sources])
    dirs = {splits[source.video_hash]: f"ep_{i}" for i, source in enumerate(sources)}
    dataset = tmp_path / "packs"
    for source in sources:
        split = splits[source.video_hash]
        clip = pain.model_copy(update={
            "end": pain.start + (25.0 if split == "test" else 8.4),
            "tags": ["shared-A", "shared-B"] if split != "dev" else ["curated-only"],
        })
        pack = ExtractedCardPack(source=source, cards=[clip])
        dst = dataset / dirs[split] / "cards.json"
        dst.parent.mkdir(parents=True)
        dst.write_text(pack.model_dump_json(), encoding="utf-8")

    group_index = tmp_path / "groups.json"
    group_index.write_text(json.dumps({
        "selection_groups": [{"depth_groups": [
            {"possible_visual_groups": {"pain": [f"{dirs[s]}::pain" for s in ("dev", "test")]}},
            {"card_ids": [f"{dirs[s]}::pain" for s in ("val", "test")]},
        ]}],
    }), encoding="utf-8")
    samples, _, split_map = build_eval_dataset(dataset, group_index_path=group_index)
    by_split = {split_map[s.video_hash]: s for s in samples}
    held_out = by_split["test"]
    assert held_out.target_card.duration == 25.0
    assert held_out.curated_uids == {by_split["dev"].sample_id}
    assert held_out.tag_fallback_uids == {by_split["val"].sample_id}
    assert held_out.acceptable_uids == {by_split["dev"].sample_id, by_split["val"].sample_id}

    monkeypatch.setattr("perihelion.eval_runner.get_settings", lambda: Settings(
        db_path=tmp_path / "day_one.db", embed_dim=64, embed_api_key="",
    ))
    disputes_path = tmp_path / "review" / "disputes.json"
    main([
        "--dataset", str(dataset), "--group-index", str(group_index),
        "--dump-disputes", str(disputes_path),
    ])
    output = capsys.readouterr().out
    assert "Cross-video test set (duration >= 15s)" in output
    assert "Hit@20" in output and "MRR@3" in output
    assert output.count(
        "| M1_old_baseline | all_equiv | 1 | 1 | 0.0% | 0.0% | 0.0% | 0.0000 | 1 | 1 |"
    ) == 2
    assert output.count(
        "| M4_both_fixed | all_equiv | 1 | 1 | 100.0% | 100.0% | 100.0% | 1.0000 | 0 | 1 |"
    ) == 2
    assert "| M4_both_fixed | curated | 1 | 1 | 100.0% |" in output
    [dispute] = json.loads(disputes_path.read_text(encoding="utf-8"))["disputes"]
    assert dispute["reasons"][0] == "long_segment_recovered"
    assert dispute["M1_old_baseline"]["stage1_top20"] == []
    assert set(dispute["M4_both_fixed"]["stage1_top20"]) == held_out.acceptable_uids
