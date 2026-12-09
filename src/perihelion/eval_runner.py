"""Concurrent offline ablation evaluator & Proposer-Verifier-Gatekeeper RSI loop.

Day 9 & Day 10 deliverables:
- Leakage-free two-track evaluation (`self_retrieval` regression vs `cross_video` transfer)
- Video-grouped `dev / val / test` splits preventing intra-video segment leakage
- Single-factor controlled ablation (`A0_utterance` -> `A1_dual` -> `A2_filter` -> `A3_bandit` -> `A4_memory`)
- `asyncio.Semaphore` bounded concurrency over frozen SQLite WAL snapshots
- Trigger-aware RSI Gatekeeper tracking `(triggered_cases, flipped_correct, flipped_wrong)`
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from perihelion.config import get_settings
from perihelion.ingest import (
    HashingTextEmbedder,
    TextEmbedder,
    create_embedder,
    discover_pack_files,
    ingest_path,
)
from perihelion.router import HybridRouter, RouteQuery
from perihelion.schemas import (
    AsrSegment,
    ChoreographyCard,
    ExtractedCardPack,
    PlannedBeat,
    PlannedCard,
)
from perihelion.store import EpisodicMemory, EvalRunRecord, PerihelionStore
from perihelion.verifier import SubBeatVerifier, find_nearest_asr_anchor

EvalTaskMode = Literal["self_retrieval", "cross_video"]
SplitName = Literal["dev", "val", "test", "all"]

# Surface cue keywords mapping spoken ASR to coarse rhetorical hint WITHOUT peeking at card.intent
_SURFACE_CUE_PATTERNS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("我敢说", "一定会", "先别划走", "你有没有"), "hook", "开场悬念引入痛点或主题"),
    (("虽然", "但是", "可是", "然而", "真正要", "够不着", "卡在"), "pain", "先承认现状再转向现实痛点"),
    (("对比", "区别", "相比", "左边", "右边", "以前", "现在"), "contrast", "正反或前后两项对照比较"),
    (("选了", "只留", "淘汰", "哪个好", "候选", "比下来"), "selection", "多个候选横向比较后选出胜出项"),
    (("部件", "模块", "组成", "闭环", "缺一不可", "拼进"), "composition", "多个部件依次装入同一整体系统"),
    (("第一步", "第二步", "接下来", "首先", "然后", "最后"), "steps", "按先后步骤递进推进"),
    (("打开", "点击", "输入", "运行", "命令行", "演示"), "demo", "具体界面与实操过程演示"),
    (("总结", "记住一句话", "归根结底", "总之"), "summary", "核心结论金句收束总结"),
)


def infer_discourse_from_asr(asr_text: str) -> tuple[str, str]:
    """Infer `(discourse_tag, discourse_hint)` strictly from spoken ASR surface cues (zero intent leak)."""
    for keywords, tag, hint in _SURFACE_CUE_PATTERNS:
        if any(kw in asr_text for kw in keywords):
            return tag, hint
    return "general", asr_text[:48]


@dataclass(frozen=True, slots=True)
class EvalSample:
    """Single evaluation query tied to its source video and acceptable cross-video target set."""

    sample_id: str
    video_hash: str
    source_prefix: str
    target_card: ChoreographyCard
    acceptable_uids: frozenset[str]
    discourse_tag: str
    inferred_hint: str


class AblationMetrics(BaseModel):
    """Single-factor evaluation metrics with explicit answerable denominator."""

    variant: str
    task_mode: EvalTaskMode
    split: SplitName
    total_queries: int
    answerable_queries: int
    unanswerable_queries: int
    hit_at_1: float
    hit_at_3: float
    recall_at_3: float
    inexecutable_top1_rate: float
    subbeat_mae: float
    missing_beat_rate: float


class RsiRuleProposal(BaseModel):
    """Candidate contrastive disambiguation rule mined from Dev-set confusion pairs."""

    mem_id: str
    rejected_card_uid: str
    chosen_card_uid: str
    support_count: int
    trigger_text: str
    rule_note: str
    activated: bool = False


class RsiGateReport(BaseModel):
    """Validation gatekeeper report deciding whether proposed rules promote."""

    policy_version: str
    dataset_hash: str
    dev_videos: int
    val_videos: int
    test_videos: int
    proposals: list[RsiRuleProposal] = Field(default_factory=list)
    triggered_val_cases: int = 0
    flipped_to_correct: int = 0
    flipped_to_wrong: int = 0
    val_hit1_before: float = 0.0
    val_hit1_after: float = 0.0
    hard_verifier_failures: int = 0
    promoted: bool = False


def split_videos_deterministically(video_hashes: Sequence[str]) -> dict[str, SplitName]:
    """Assign whole videos into 60% dev / 20% val / 20% test so same-video cards never leak across splits."""
    unique = sorted(set(video_hashes))
    n = len(unique)
    if n < 3:
        return {vh: "dev" for vh in unique}

    dev_end = max(1, round(n * 0.60))
    val_end = max(dev_end + 1, round(n * 0.80))
    val_end = min(val_end, n - 1) if n >= 3 else n

    mapping: dict[str, SplitName] = {}
    for idx, vh in enumerate(unique):
        if idx < dev_end:
            mapping[vh] = "dev"
        elif idx < val_end:
            mapping[vh] = "val"
        else:
            mapping[vh] = "test"
    return mapping


def load_cross_video_clusters(
    packs: Sequence[tuple[Path, ExtractedCardPack]],
    group_index_path: Path | None = None,
) -> dict[str, set[str]]:
    """Build `card_uid -> set of acceptable equivalent card_uids from OTHER videos`."""
    dir_id_to_uid: dict[str, str] = {}
    uid_to_prefix: dict[str, str] = {}
    all_cards: list[ChoreographyCard] = []

    for path, pack in packs:
        prefix = f"{pack.source.author}:{pack.source.video_hash}:"
        for card in pack.materialize_cards():
            all_cards.append(card)
            uid_to_prefix[card.card_uid] = prefix
            dir_id_to_uid[f"{path.parent.name}::{card.id}"] = card.card_uid

    clusters: list[set[str]] = []
    if group_index_path is not None and group_index_path.exists():
        raw = json.loads(group_index_path.read_text(encoding="utf-8"))
        for sg in raw.get("selection_groups", []):
            for dg in sg.get("depth_groups", []):
                vis_groups = dg.get("possible_visual_groups") or {}
                if vis_groups:
                    for members in vis_groups.values():
                        mapped = {dir_id_to_uid[m] for m in members if m in dir_id_to_uid}
                        if len(mapped) >= 2:
                            clusters.append(mapped)
                else:
                    mapped = {
                        dir_id_to_uid[m] for m in dg.get("card_ids", []) if m in dir_id_to_uid
                    }
                    if len(mapped) >= 2:
                        clusters.append(mapped)

        for dec in raw.get("contextual_user_decisions", []):
            for cl in dec.get("clusters", []):
                mapped = {dir_id_to_uid[m] for m in cl.get("cards", []) if m in dir_id_to_uid}
                if len(mapped) >= 2:
                    clusters.append(mapped)

    # Fallback / supplement: cards sharing >= 2 normalized rhetorical tags across different videos
    tag_buckets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for card in all_cards:
        stags = sorted(set(card.tags))
        for i in range(len(stags)):
            for j in range(i + 1, len(stags)):
                tag_buckets[(stags[i], stags[j])].add(card.card_uid)
    for members in tag_buckets.values():
        if 2 <= len(members) <= 40:
            clusters.append(members)

    equiv: dict[str, set[str]] = defaultdict(set)
    card_by_uid = {c.card_uid: c for c in all_cards}
    for group in clusters:
        for uid in group:
            src_prefix = uid_to_prefix[uid]
            src_dur = card_by_uid[uid].duration
            for cand_uid in group:
                if uid_to_prefix[cand_uid] == src_prefix:
                    continue
                cand_dur = card_by_uid[cand_uid].duration
                # Must also be temporally executable within [0.5x, 2.0x] of target span
                if 0.5 * cand_dur <= src_dur <= 2.0 * cand_dur:
                    equiv[uid].add(cand_uid)
    return equiv


def build_eval_dataset(
    dataset_path: Path,
    *,
    group_index_path: Path | None = None,
) -> tuple[list[EvalSample], str, dict[str, SplitName]]:
    """Load extracted card packs into leakage-controlled `EvalSample` items + dataset SHA-256."""
    files = discover_pack_files(dataset_path)
    hasher = hashlib.sha256()
    packs: list[tuple[Path, ExtractedCardPack]] = []
    for f in files:
        raw_bytes = f.read_bytes()
        hasher.update(raw_bytes)
        pack = ExtractedCardPack.model_validate_json(raw_bytes.decode("utf-8"))
        packs.append((f, pack))

    dataset_hash = hasher.hexdigest()[:12]
    split_map = split_videos_deterministically([p.source.video_hash for _, p in packs])
    equiv_map = load_cross_video_clusters(packs, group_index_path=group_index_path)

    samples: list[EvalSample] = []
    for _, pack in packs:
        vhash = pack.source.video_hash
        prefix = f"{pack.source.author}:{vhash}:"
        for card in pack.materialize_cards():
            asr_text = " ".join(s.text for s in card.asr if s.text).strip()
            if not asr_text:
                continue
            tag, hint = infer_discourse_from_asr(asr_text)
            samples.append(
                EvalSample(
                    sample_id=card.card_uid,
                    video_hash=vhash,
                    source_prefix=prefix,
                    target_card=card,
                    acceptable_uids=frozenset(equiv_map.get(card.card_uid, set())),
                    discourse_tag=tag,
                    inferred_hint=hint,
                )
            )
    return samples, dataset_hash, split_map


def synthesize_aligned_plan(
    selected: ChoreographyCard,
    target_start: float,
    target_end: float,
    asr_segments: Sequence[AsrSegment],
    *,
    snap_to_asr: bool = True,
) -> PlannedCard:
    """ deterministically map a selected card's relative `clip_sec` beats onto target `[start, end]`."""
    target_span = max(0.5, target_end - target_start)
    scale = target_span / max(0.5, selected.duration)
    sorted_starts = sorted({s.start for s in asr_segments})

    beats: list[PlannedBeat] = []
    prev_sec = target_start - 0.01
    anchored_first_in_seg: set[int] = set()

    for idx, action in enumerate(selected.actions):
        raw_t = target_start + action.clip_sec * scale
        raw_t = min(max(raw_t, target_start), target_end)

        if snap_to_asr and sorted_starts:
            nearest = find_nearest_asr_anchor(raw_t, sorted_starts)
            seg_i = next(
                (i for i, s in enumerate(asr_segments) if s.start <= raw_t <= s.end),
                None,
            )
            if idx == 0 or (seg_i is not None and seg_i not in anchored_first_in_seg):
                if target_start <= nearest <= target_end and abs(raw_t - nearest) <= 1.2:
                    raw_t = nearest
                if seg_i is not None:
                    anchored_first_in_seg.add(seg_i)

        if raw_t <= prev_sec:
            raw_t = min(target_end, round(prev_sec + 0.05, 3))
        prev_sec = raw_t
        beats.append(PlannedBeat(cue=action.cue, trigger_sec=round(raw_t, 3)))

    mats = [f"slot_{i + 1}:{m}" for i, m in enumerate(selected.materials)]
    return PlannedCard(
        card_uid=selected.card_uid,
        start=target_start,
        end=target_end,
        materials=mats,
        beats=beats,
    )


def compute_subbeat_mae(
    predicted_beats: Sequence[PlannedBeat],
    expert_card: ChoreographyCard,
) -> tuple[float, float]:
    """Compare predicted trigger_sec against expert `source_sec` by proportional order + missing rate."""
    m_exp = len(expert_card.actions)
    m_pred = len(predicted_beats)
    if m_exp == 0:
        return 0.0, 0.0
    if m_pred == 0:
        return expert_card.duration, 1.0

    missing_rate = max(0, m_exp - m_pred) / m_exp
    paired = min(m_exp, m_pred)
    errors = [
        abs(predicted_beats[i].trigger_sec - expert_card.actions[i].source_sec)
        for i in range(paired)
    ]
    return sum(errors) / len(errors), missing_rate


async def evaluate_variant_async(
    store: PerihelionStore,
    samples: Sequence[EvalSample],
    *,
    embedder: TextEmbedder | None = None,
    variant: str,
    task_mode: EvalTaskMode,
    split: SplitName = "all",
    intent_weight: float = 0.88,
    utterance_weight: float = 0.12,
    structural_weight: float = 0.12,
    apply_hard_filter: bool = True,
    use_bandit: bool = True,
    use_memory: bool = True,
    oracle_intent: bool = False,
    concurrency: int = 8,
) -> tuple[AblationMetrics, list[tuple[EvalSample, list[str]]]]:
    """Evaluate a single controlled router configuration concurrently with `asyncio.Semaphore`."""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    router = HybridRouter(
        store=store,
        embedder=emb,
        intent_weight=intent_weight,
        utterance_weight=utterance_weight,
        structural_weight=structural_weight,
    )

    # Pre-warm batch embeddings on main thread so concurrent workers hit cache with zero 429s
    warm_texts: list[str] = []
    for s in samples:
        u_txt = " ".join(seg.text for seg in s.target_card.asr if seg.text)
        h_txt = (s.target_card.intent if oracle_intent else s.inferred_hint) or u_txt
        warm_texts.extend((h_txt, u_txt or h_txt))
        if use_memory:
            warm_texts.append(f"{h_txt} {u_txt}".strip())
    if warm_texts:
        emb.embed_batch(warm_texts)

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _eval_one(sample: EvalSample) -> tuple[EvalSample, list[ChoreographyCard]]:
        async with sem:
            card = sample.target_card
            hint = card.intent if oracle_intent else sample.inferred_hint
            d_tag = (
                router.taxonomy.infer_primary_bucket(card)
                if oracle_intent
                else sample.discourse_tag
            )
            q = RouteQuery(
                asr_segments=card.asr if apply_hard_filter else [],
                asr_text=" ".join(s.text for s in card.asr if s.text),
                discourse_hint=hint,
                discourse_tag=d_tag,
                duration_sec=card.duration if apply_hard_filter else None,
                max_materials=len(card.materials) + 2 if apply_hard_filter else None,
                exclude_card_prefixes=(
                    [sample.source_prefix] if task_mode == "cross_video" else []
                ),
                top_k=30,
                final_top_k=3,
            )
            hits = await asyncio.to_thread(
                router.route,
                q,
                explore=False,
                use_bandit=use_bandit,
                use_memory=use_memory,
            )
            return sample, [h.card for h in hits]

    outcomes = await asyncio.gather(*(_eval_one(s) for s in samples))

    answerable = 0
    unanswerable = 0
    hit1_sum = 0.0
    hit3_sum = 0.0
    recall3_sum = 0.0
    inexec_sum = 0.0
    mae_sum = 0.0
    miss_beat_sum = 0.0
    predictions: list[tuple[EvalSample, list[str]]] = []

    for sample, pred_cards in outcomes:
        pred_uids = [c.card_uid for c in pred_cards]
        predictions.append((sample, pred_uids))

        gold = (
            frozenset({sample.target_card.card_uid})
            if task_mode == "self_retrieval"
            else sample.acceptable_uids
        )
        if not gold:
            unanswerable += 1
            continue

        answerable += 1
        if pred_uids and pred_uids[0] in gold:
            hit1_sum += 1.0
        overlap = sum(1 for u in pred_uids[:3] if u in gold)
        if overlap > 0:
            hit3_sum += 1.0
        recall3_sum += overlap / min(3, len(gold))

        if pred_cards:
            top1 = pred_cards[0]
            t_dur = sample.target_card.duration
            if not (0.5 * top1.duration <= t_dur <= 2.0 * top1.duration):
                inexec_sum += 1.0
            planned = synthesize_aligned_plan(
                top1,
                sample.target_card.start,
                sample.target_card.end,
                sample.target_card.asr,
            )
            mae, miss = compute_subbeat_mae(planned.beats, sample.target_card)
            mae_sum += mae
            miss_beat_sum += miss
        else:
            inexec_sum += 1.0
            mae_sum += sample.target_card.duration
            miss_beat_sum += 1.0

    denom = max(1, answerable)
    metrics = AblationMetrics(
        variant=variant,
        task_mode=task_mode,
        split=split,
        total_queries=len(samples),
        answerable_queries=answerable,
        unanswerable_queries=unanswerable,
        hit_at_1=round(hit1_sum / denom, 4),
        hit_at_3=round(hit3_sum / denom, 4),
        recall_at_3=round(recall3_sum / denom, 4),
        inexecutable_top1_rate=round(inexec_sum / denom, 4),
        subbeat_mae=round(mae_sum / denom, 4),
        missing_beat_rate=round(miss_beat_sum / denom, 4),
    )
    return metrics, predictions


async def run_ablation_suite(
    store: PerihelionStore,
    samples: Sequence[EvalSample],
    *,
    embedder: TextEmbedder | None = None,
    task_mode: EvalTaskMode = "cross_video",
    split: SplitName = "all",
    concurrency: int = 8,
) -> list[AblationMetrics]:
    """Run 6 single-factor controlled ablations isolating each architectural component."""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    configs = (
        ("A0_utterance_only", 0.0, 1.0, 0.0, False, False, False),
        ("A1_dual_65_35", 0.65, 0.35, 0.0, False, False, False),
        ("A2_detopic_88_12", 0.88, 0.12, 0.0, False, False, False),
        ("A3_plus_hard_filter", 0.88, 0.12, 0.0, True, False, False),
        ("A4_plus_struct_tag", 0.88, 0.12, 0.12, True, False, False),
        ("A5_plus_bandit_mem", 0.88, 0.12, 0.12, True, True, True),
    )
    results: list[AblationMetrics] = []
    for name, iw, uw, sw, hf, ub, um in configs:
        m, _ = await evaluate_variant_async(
            store,
            samples,
            embedder=emb,
            variant=name,
            task_mode=task_mode,
            split=split,
            intent_weight=iw,
            utterance_weight=uw,
            structural_weight=sw,
            apply_hard_filter=hf,
            use_bandit=ub,
            use_memory=um,
            concurrency=concurrency,
        )
        results.append(m)
    return results


async def run_rsi_cycle(
    store: PerihelionStore,
    samples: Sequence[EvalSample],
    split_map: dict[str, SplitName],
    *,
    embedder: TextEmbedder | None = None,
    dataset_hash: str,
    policy_version: str = "rsi-v1",
    min_support: int = 2,
    concurrency: int = 8,
) -> RsiGateReport:
    """Day 10 Offline RSI: Mine Dev confusions -> Validate triggered impact on Val -> Gatekeep."""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    dev_samples = [s for s in samples if split_map.get(s.video_hash) == "dev" and s.acceptable_uids]
    val_samples = [s for s in samples if split_map.get(s.video_hash) == "val" and s.acceptable_uids]
    if not val_samples:
        val_samples = dev_samples

    # 1. Evaluate frozen baseline on Dev & Val
    _, dev_preds = await evaluate_variant_async(
        store,
        dev_samples,
        embedder=emb,
        variant="rsi_dev_base",
        task_mode="cross_video",
        split="dev",
        concurrency=concurrency,
    )
    val_before, val_preds_before = await evaluate_variant_async(
        store,
        val_samples,
        embedder=emb,
        variant="rsi_val_before",
        task_mode="cross_video",
        split="val",
        concurrency=concurrency,
    )

    # 2. Proposer: Mine top confusion pairs strictly from Dev split
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_triggers: defaultdict[tuple[str, str], list[str]] = defaultdict(list)

    for sample, pred_uids in dev_preds:
        if not pred_uids or pred_uids[0] in sample.acceptable_uids:
            continue
        wrong_uid = pred_uids[0]
        # Prefer an acceptable card already recalled in Top-3, else deterministic first acceptable
        right_uid = next(
            (u for u in pred_uids[1:] if u in sample.acceptable_uids),
            min(sample.acceptable_uids),
        )
        pair_counts[(wrong_uid, right_uid)] += 1
        asr_txt = " ".join(s.text for s in sample.target_card.asr if s.text)
        pair_triggers[(wrong_uid, right_uid)].append(f"{sample.inferred_hint} {asr_txt[:40]}")

    proposals: list[RsiRuleProposal] = []
    candidate_mem_ids: list[str] = []

    for (wrong_uid, right_uid), count in pair_counts.most_common(8):
        w_card = store.get_card(wrong_uid)
        r_card = store.get_card(right_uid)
        if w_card is None or r_card is None:
            continue
        mem_id = f"rsi_{policy_version}_{ hashlib.sha1(f'{wrong_uid}->{right_uid}'.encode()).hexdigest()[:8]}"
        trig_txt = " ".join(pair_triggers[(wrong_uid, right_uid)][:3])
        note = (
            f"RSI辨析[{w_card.id} vs {r_card.id}]："
            f"「{w_card.title}」侧重{w_card.intent[:24]}；"
            f"当前语境更契合「{r_card.title}」（{r_card.intent[:24]}）"
        )
        enough_evidence = count >= min_support
        proposals.append(
            RsiRuleProposal(
                mem_id=mem_id,
                rejected_card_uid=wrong_uid,
                chosen_card_uid=right_uid,
                support_count=count,
                trigger_text=trig_txt,
                rule_note=note,
                activated=enough_evidence,
            )
        )
        store.upsert_memory(
            EpisodicMemory(
                mem_id=mem_id,
                mem_type="disambiguation",
                trigger_text=trig_txt,
                rejected_card_uid=wrong_uid,
                chosen_card_uid=right_uid,
                rule_note=note,
                active=enough_evidence,
            ),
            trigger_vec=emb.embed(trig_txt),
        )
        if enough_evidence:
            candidate_mem_ids.append(mem_id)

    # 3. Verifier & Gatekeeper on held-out Val split
    val_after, val_preds_after = await evaluate_variant_async(
        store,
        val_samples,
        embedder=emb,
        variant="rsi_val_after",
        task_mode="cross_video",
        split="val",
        concurrency=concurrency,
    )

    active_pairs = {(p.rejected_card_uid, p.chosen_card_uid) for p in proposals if p.activated}
    active_uids = {u for pair in active_pairs for u in pair}

    triggered_cases = 0
    flipped_correct = 0
    flipped_wrong = 0
    verifier = SubBeatVerifier(store=store)
    hard_failures = 0

    for (sample, before_uids), (_, after_uids) in zip(
        val_preds_before, val_preds_after, strict=True
    ):
        involved = bool((set(before_uids) | set(after_uids)) & active_uids)
        if involved:
            triggered_cases += 1
        was_ok = bool(before_uids and before_uids[0] in sample.acceptable_uids)
        now_ok = bool(after_uids and after_uids[0] in sample.acceptable_uids)
        if not was_ok and now_ok:
            flipped_correct += 1
        elif was_ok and not now_ok:
            flipped_wrong += 1

        if after_uids:
            top_card = store.get_card(after_uids[0])
            if top_card is not None:
                plan = synthesize_aligned_plan(
                    top_card,
                    sample.target_card.start,
                    sample.target_card.end,
                    sample.target_card.asr,
                )
                vres = verifier.verify([plan], sample.target_card.asr)
                if any(v.rule in ("unknown_card", "material_slots", "interval_bounds") for v in vres.violations):
                    hard_failures += 1

    promoted = (
        bool(candidate_mem_ids)
        and hard_failures == 0
        and flipped_correct > flipped_wrong
        and val_after.hit_at_1 >= val_before.hit_at_1
    )

    if not promoted and candidate_mem_ids:
        # Auto-rollback: deactivate candidate rules so Val/Test never regress
        for prop in proposals:
            if prop.mem_id in candidate_mem_ids:
                prop.activated = False
                store.upsert_memory(
                    EpisodicMemory(
                        mem_id=prop.mem_id,
                        mem_type="disambiguation",
                        trigger_text=prop.trigger_text,
                        rejected_card_uid=prop.rejected_card_uid,
                        chosen_card_uid=prop.chosen_card_uid,
                        rule_note=prop.rule_note,
                        active=False,
                    )
                )

    dev_vids = sum(1 for v in split_map.values() if v == "dev")
    val_vids = sum(1 for v in split_map.values() if v == "val")
    test_vids = sum(1 for v in split_map.values() if v == "test")

    report = RsiGateReport(
        policy_version=policy_version,
        dataset_hash=dataset_hash,
        dev_videos=dev_vids,
        val_videos=val_vids,
        test_videos=test_vids,
        proposals=proposals,
        triggered_val_cases=triggered_cases,
        flipped_to_correct=flipped_correct,
        flipped_to_wrong=flipped_wrong,
        val_hit1_before=val_before.hit_at_1,
        val_hit1_after=val_after.hit_at_1 if promoted else val_before.hit_at_1,
        hard_verifier_failures=hard_failures,
        promoted=promoted,
    )

    store.record_eval_run(
        EvalRunRecord(
            run_id=f"run_{policy_version}_{dataset_hash}",
            policy_version=policy_version,
            dataset_hash=dataset_hash,
            recall_at_3=val_after.recall_at_3 if promoted else val_before.recall_at_3,
            hit_at_1=val_after.hit_at_1 if promoted else val_before.hit_at_1,
            subbeat_mae=val_after.subbeat_mae if promoted else val_before.subbeat_mae,
            promoted=promoted,
            metrics_json=json.dumps(
                {
                    "total_cards": store.count_cards(),
                    "rsi_report": report.model_dump(mode="json"),
                },
                ensure_ascii=False,
            ),
        )
    )
    return report


async def _cli_main_async(args: argparse.Namespace) -> None:
    cfg = get_settings()
    db_path = args.db or cfg.db_path
    dataset_path = args.dataset or cfg.samples_dir
    group_idx = args.group_index
    if group_idx is None:
        default_group_idx = cfg.db_path.parents[1] / "自媒体动效库" / "整理" / "选型组合索引.json"
        if default_group_idx.exists():
            group_idx = default_group_idx

    embedder = create_embedder(cfg)
    store = PerihelionStore(db_path=db_path, embed_dim=embedder.dim)
    if store.count_cards() == 0:
        ingest_path(dataset_path, store, embedder=embedder)

    samples, ds_hash, split_map = build_eval_dataset(dataset_path, group_index_path=group_idx)
    print(
        f"[Dataset Manifest] hash={ds_hash} | db_cards={store.count_cards()} | "
        f"dim={embedder.dim} | eval_samples={len(samples)} | videos={len(split_map)}"
    )

    self_reg, _ = await evaluate_variant_async(
        store,
        samples[: min(200, len(samples))],
        embedder=embedder,
        variant="Regression_SelfRetrieval_ASR",
        task_mode="self_retrieval",
        concurrency=args.concurrency,
    )
    print(
        f"[Self-Retrieval Regression] queries={self_reg.answerable_queries} | "
        f"Hit@1={self_reg.hit_at_1:.1%} | Hit@3={self_reg.hit_at_3:.1%} | MAE={self_reg.subbeat_mae:.2f}s"
    )

    test_samples = [s for s in samples if split_map.get(s.video_hash) == "test"] or samples
    ablations = await run_ablation_suite(
        store,
        test_samples,
        embedder=embedder,
        task_mode="cross_video",
        split="test",
        concurrency=args.concurrency,
    )
    print("\n[Cross-Video Transfer Single-Factor Ablation (Excludes Same-Video Cards)]")
    for m in ablations:
        print(
            f"  {m.variant:<22} | ans={m.answerable_queries}/{m.total_queries} | "
            f"Hit@1={m.hit_at_1:.1%} | Hit@3={m.hit_at_3:.1%} | Recall@3={m.recall_at_3:.1%} | "
            f"Inexec={m.inexecutable_top1_rate:.1%} | MAE={m.subbeat_mae:.2f}s"
        )

    rsi = await run_rsi_cycle(
        store,
        samples,
        split_map,
        embedder=embedder,
        dataset_hash=ds_hash,
        policy_version=args.policy_version,
        min_support=args.min_support,
        concurrency=args.concurrency,
    )
    print(
        f"\n[RSI Gatekeeper ({rsi.policy_version})] proposals={len(rsi.proposals)} | "
        f"triggered_val={rsi.triggered_val_cases} | +correct={rsi.flipped_to_correct} "
        f"-wrong={rsi.flipped_to_wrong} | Val Hit@1: {rsi.val_hit1_before:.1%} -> "
        f"{rsi.val_hit1_after:.1%} | promoted={rsi.promoted}"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run Perihelion leakage-free offline evaluation & RSI.")
    parser.add_argument("--dataset", type=Path, help="Extracted card JSON file or directory.")
    parser.add_argument("--db", type=Path, help="SQLite database path.")
    parser.add_argument("--group-index", type=Path, default=None, help="Optional 选型组合索引.json path.")
    parser.add_argument("--policy-version", default="rsi-v1", help="Policy version tag.")
    parser.add_argument("--min-support", type=int, default=2, help="Min Dev error count to activate rule.")
    parser.add_argument("--concurrency", type=int, default=8, help="Max concurrent evaluation coroutines.")
    args = parser.parse_args(argv)
    asyncio.run(_cli_main_async(args))


if __name__ == "__main__":
    main()
