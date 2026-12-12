"""Two-stage cross-video ablation evaluation and optional RSI gatekeeping."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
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
from perihelion.router import CandidateCard, HybridRouter, RouteQuery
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
    discourse_tag: str
    inferred_hint: str
    curated_uids: frozenset[str] = frozenset()
    tag_fallback_uids: frozenset[str] = frozenset()

    @property
    def acceptable_uids(self) -> frozenset[str]:
        return self.curated_uids | self.tag_fallback_uids


@dataclass(frozen=True, slots=True)
class EvalOutcome:
    sample: EvalSample
    stage1: list[CandidateCard]
    final: list[CandidateCard]

    @property
    def final_uids(self) -> list[str]:
        return [hit.card.card_uid for hit in self.final]


class RankingMetrics(BaseModel):
    answerable_queries: int
    hit_at_20: float
    hit_at_1: float
    hit_at_3: float
    mrr_at_3: float
    recall_at_3: float


class AblationMetrics(RankingMetrics):
    """Single-factor evaluation metrics with explicit answerable denominator."""

    variant: str
    task_mode: EvalTaskMode
    split: SplitName
    total_queries: int
    unanswerable_queries: int
    zero_candidate_queries: int
    short_result_queries: int
    duration_fit_top1_rate: float
    curated: RankingMetrics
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

    dev_end = min(n - 2, max(1, round(n * 0.60)))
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
) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """Return separate curated and shared-tag cross-video answer maps."""
    dir_id_to_uid: dict[str, str] = {}
    uid_to_video: dict[str, str] = {}
    all_cards: list[ChoreographyCard] = []

    for path, pack in packs:
        for card in pack.materialize_cards():
            all_cards.append(card)
            uid_to_video[card.card_uid] = pack.source.video_hash
            dir_id_to_uid[f"{path.parent.name}::{card.id}"] = card.card_uid

    curated_groups: list[set[str]] = []
    if group_index_path is not None and group_index_path.exists():
        raw = json.loads(group_index_path.read_text(encoding="utf-8"))
        for sg in raw.get("selection_groups", []):
            for dg in sg.get("depth_groups", []):
                for members in (dg.get("possible_visual_groups") or {}).values():
                    mapped = {dir_id_to_uid[m] for m in members if m in dir_id_to_uid}
                    if len(mapped) >= 2:
                        curated_groups.append(mapped)

    # Fallback / supplement: cards sharing >= 2 normalized rhetorical tags across different videos
    tag_buckets: dict[tuple[str, str], set[str]] = defaultdict(set)
    for card in all_cards:
        for pair in combinations(sorted(set(card.tags)), 2):
            tag_buckets[pair].add(card.card_uid)

    def cross_video_equiv(groups: Sequence[set[str]]) -> dict[str, frozenset[str]]:
        equiv: dict[str, set[str]] = defaultdict(set)
        for group in groups:
            for uid in group:
                equiv[uid].update(
                    cand_uid for cand_uid in group if uid_to_video[cand_uid] != uid_to_video[uid]
                )
        return {uid: frozenset(values) for uid, values in equiv.items() if values}

    return (
        cross_video_equiv(curated_groups),
        cross_video_equiv([group for group in tag_buckets.values() if 2 <= len(group) <= 40]),
    )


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

    if group_index_path is not None and group_index_path.exists():
        hasher.update(group_index_path.read_bytes())
    dataset_hash = hasher.hexdigest()[:12]
    split_map = split_videos_deterministically([p.source.video_hash for _, p in packs])
    curated_map, tag_map = load_cross_video_clusters(packs, group_index_path=group_index_path)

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
                    discourse_tag=tag,
                    inferred_hint=hint,
                    curated_uids=curated_map.get(card.card_uid, frozenset()),
                    tag_fallback_uids=tag_map.get(card.card_uid, frozenset()),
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


def _ranking_metrics(
    outcomes: Sequence[EvalOutcome], task_mode: EvalTaskMode, *, curated_only: bool = False
) -> RankingMetrics:
    answerable = hit20 = hit1 = hit3 = 0
    reciprocal_rank = recall3 = 0.0
    for outcome in outcomes:
        sample = outcome.sample
        if task_mode == "self_retrieval":
            gold = {sample.target_card.card_uid}
        else:
            gold = sample.curated_uids if curated_only else sample.acceptable_uids
        if not gold:
            continue

        answerable += 1
        hit20 += any(hit.card.card_uid in gold for hit in outcome.stage1[:20])
        ranks = [i for i, uid in enumerate(outcome.final_uids[:3], 1) if uid in gold]
        if ranks:
            hit1 += ranks[0] == 1
            hit3 += 1
            reciprocal_rank += 1 / ranks[0]
        recall3 += len(ranks) / min(3, len(gold))

    denom = max(1, answerable)
    return RankingMetrics(
        answerable_queries=answerable,
        hit_at_20=round(hit20 / denom, 4),
        hit_at_1=round(hit1 / denom, 4),
        hit_at_3=round(hit3 / denom, 4),
        mrr_at_3=round(reciprocal_rank / denom, 4),
        recall_at_3=round(recall3 / denom, 4),
    )


def _summarize_outcomes(
    outcomes: Sequence[EvalOutcome], variant: str, task_mode: EvalTaskMode, split: SplitName
) -> AblationMetrics:
    ranking = _ranking_metrics(outcomes, task_mode)
    zero_candidates = short_results = top1_count = duration_fits = 0
    inexec_sum = mae_sum = miss_beat_sum = 0.0
    for outcome in outcomes:
        target = outcome.sample.target_card
        top1 = outcome.final[0].card if outcome.final else None
        fits = top1 is not None and 0.5 * top1.duration <= target.duration <= 2.0 * top1.duration
        zero_candidates += top1 is None
        short_results += len(outcome.final) < 3
        top1_count += top1 is not None
        duration_fits += fits

        # Keep the legacy plan diagnostics available to the RSI ledger.
        if task_mode == "cross_video" and not outcome.sample.acceptable_uids:
            continue
        inexec_sum += not fits
        if top1 is None:
            mae_sum += target.duration
            miss_beat_sum += 1.0
        else:
            planned = synthesize_aligned_plan(top1, target.start, target.end, target.asr)
            mae, miss = compute_subbeat_mae(planned.beats, target)
            mae_sum += mae
            miss_beat_sum += miss

    denom = max(1, ranking.answerable_queries)
    return AblationMetrics(
        **ranking.model_dump(),
        variant=variant,
        task_mode=task_mode,
        split=split,
        total_queries=len(outcomes),
        unanswerable_queries=len(outcomes) - ranking.answerable_queries,
        zero_candidate_queries=zero_candidates,
        short_result_queries=short_results,
        duration_fit_top1_rate=round(duration_fits / max(1, top1_count), 4),
        curated=_ranking_metrics(outcomes, task_mode, curated_only=True),
        inexecutable_top1_rate=round(inexec_sum / denom, 4),
        subbeat_mae=round(mae_sum / denom, 4),
        missing_beat_rate=round(miss_beat_sum / denom, 4),
    )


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
    structural_weight: float = 0.04,
    strict_duration_filter: bool = False,
    apply_soft_duration_penalty: bool = True,
    apply_material_filter: bool = True,
    use_bandit: bool = False,
    use_memory: bool = False,
    oracle_intent: bool = False,
    concurrency: int = 8,
    top_k: int = 20,
) -> tuple[AblationMetrics, list[EvalOutcome]]:
    """Evaluate a router configuration and collect both stages from each query."""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    router = HybridRouter(
        store=store,
        embedder=emb,
        intent_weight=intent_weight,
        utterance_weight=utterance_weight,
        structural_weight=structural_weight,
    )
    sem = asyncio.Semaphore(max(1, concurrency))

    def _query(sample: EvalSample) -> RouteQuery:
        card = sample.target_card
        return RouteQuery(
            asr_text=" ".join(s.text for s in card.asr if s.text),
            discourse_hint=card.intent if oracle_intent else sample.inferred_hint,
            discourse_tag=(
                router.taxonomy.infer_primary_bucket(card) if oracle_intent else sample.discourse_tag
            ),
            duration_sec=(
                card.duration if strict_duration_filter or apply_soft_duration_penalty else None
            ),
            strict_duration_filter=strict_duration_filter,
            max_materials=len(card.materials) + 2 if apply_material_filter else None,
            exclude_card_prefixes=[sample.source_prefix] if task_mode == "cross_video" else [],
            top_k=top_k,
            final_top_k=3,
        )

    def _route(sample: EvalSample, query: RouteQuery) -> EvalOutcome:
        stage1 = router.retrieve_stage1(query)
        final = router.rerank_stage2(
            stage1, query, explore=False, use_bandit=use_bandit, use_memory=use_memory
        )
        return EvalOutcome(sample, stage1, final)

    async def _eval_one(sample: EvalSample, query: RouteQuery) -> EvalOutcome:
        async with sem:
            return await asyncio.to_thread(_route, sample, query)

    queries = [_query(sample) for sample in samples]
    # Warm the embedding cache before concurrent retrieval.
    warm_texts: list[str] = []
    for query in queries:
        hint = query.resolved_intent_text()
        utterance = query.resolved_utterance_text()
        warm_texts.extend((hint, utterance or hint))
        if use_memory:
            warm_texts.append(f"{hint} {utterance}".strip())
    if warm_texts:
        emb.embed_batch(warm_texts)

    outcomes = await asyncio.gather(
        *(_eval_one(sample, query) for sample, query in zip(samples, queries, strict=True))
    )
    return _summarize_outcomes(outcomes, variant, task_mode, split), outcomes


async def run_ablation_suite(
    store: PerihelionStore,
    samples: Sequence[EvalSample],
    *,
    embedder: TextEmbedder | None = None,
    task_mode: EvalTaskMode = "cross_video",
    split: SplitName = "all",
    concurrency: int = 8,
    traces: dict[str, list[EvalOutcome]] | None = None,
) -> list[AblationMetrics]:
    """Compare channel baselines and the 2x2 duration/structure matrix."""
    emb = embedder or HashingTextEmbedder(dim=store.embed_dim)
    configs = (
        # Variant, intent, utterance, structure, strict duration, soft duration
        ("B0_utterance_only", 0.00, 1.00, 0.00, False, False),
        ("B1_intent_only", 1.00, 0.00, 0.00, False, False),
        ("M1_old_baseline", 0.88, 0.12, 0.12, True, False),
        ("M2_soft_dur_only", 0.88, 0.12, 0.12, False, True),
        ("M3_low_struct_only", 0.88, 0.12, 0.04, True, False),
        ("M4_both_fixed", 0.88, 0.12, 0.04, False, True),
    )
    results: list[AblationMetrics] = []
    for name, intent, utterance, structure, strict_duration, soft_duration in configs:
        metrics, outcomes = await evaluate_variant_async(
            store,
            samples,
            embedder=emb,
            variant=name,
            task_mode=task_mode,
            split=split,
            intent_weight=intent,
            utterance_weight=utterance,
            structural_weight=structure,
            strict_duration_filter=strict_duration,
            apply_soft_duration_penalty=soft_duration,
            apply_material_filter=True,
            use_bandit=False,
            use_memory=False,
            concurrency=concurrency,
        )
        results.append(metrics)
        if traces is not None:
            traces[name] = outcomes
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
        structural_weight=0.12,
        strict_duration_filter=True,
        use_bandit=True,
        use_memory=True,
        top_k=30,
        concurrency=concurrency,
    )
    val_before, val_preds_before = await evaluate_variant_async(
        store,
        val_samples,
        embedder=emb,
        variant="rsi_val_before",
        task_mode="cross_video",
        split="val",
        structural_weight=0.12,
        strict_duration_filter=True,
        use_bandit=True,
        use_memory=True,
        top_k=30,
        concurrency=concurrency,
    )

    # 2. Proposer: Mine top confusion pairs strictly from Dev split
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_triggers: defaultdict[tuple[str, str], list[str]] = defaultdict(list)

    for outcome in dev_preds:
        sample, pred_uids = outcome.sample, outcome.final_uids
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
        structural_weight=0.12,
        strict_duration_filter=True,
        use_bandit=True,
        use_memory=True,
        top_k=30,
        concurrency=concurrency,
    )

    active_pairs = {(p.rejected_card_uid, p.chosen_card_uid) for p in proposals if p.activated}
    active_uids = {u for pair in active_pairs for u in pair}

    triggered_cases = 0
    flipped_correct = 0
    flipped_wrong = 0
    verifier = SubBeatVerifier(store=store)
    hard_failures = 0

    for before, after in zip(val_preds_before, val_preds_after, strict=True):
        sample = before.sample
        before_uids, after_uids = before.final_uids, after.final_uids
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


def _print_ablation_table(title: str, metrics: Sequence[AblationMetrics]) -> None:
    print(f"\n### {title}")
    print(
        "| Variant | Gold | Total | Answerable | Hit@20 | Hit@1 | Hit@3 | MRR@3 | "
        "Zero | <3 results | Duration fit Top-1 |"
    )
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for m in metrics:
        for label, ranks in (("curated", m.curated), ("all_equiv", m)):
            print(
                f"| {m.variant} | {label} | {m.total_queries} | {ranks.answerable_queries} | "
                f"{ranks.hit_at_20:.1%} | {ranks.hit_at_1:.1%} | {ranks.hit_at_3:.1%} | "
                f"{ranks.mrr_at_3:.4f} | {m.zero_candidate_queries} | {m.short_result_queries} | "
                f"{m.duration_fit_top1_rate:.1%} |"
            )


def _dump_disputes(
    path: Path, old: Sequence[EvalOutcome], new: Sequence[EvalOutcome], dataset_hash: str
) -> int:
    def _candidates(outcome: EvalOutcome) -> dict:
        return {
            "stage1_top20": [hit.card.card_uid for hit in outcome.stage1],
            "final_top3": [
                {
                    "card_uid": hit.card.card_uid,
                    "title": hit.card.title,
                    "duration": hit.card.duration,
                    "final_score": hit.final_score,
                    "duration_penalty": hit.duration_penalty,
                }
                for hit in outcome.final
            ],
        }

    buckets: dict[str, list[dict]] = {
        "long_segment_recovered": [],
        "new_top1_unlabeled": [],
        "new_top1_tag_only": [],
        "old_hit_lost": [],
    }
    for before, after in zip(old, new, strict=True):
        sample = after.sample
        target = sample.target_card
        gold = sample.acceptable_uids
        new_uids = after.final_uids
        old_hits = gold.intersection(before.final_uids)
        new_hits = gold.intersection(new_uids)
        top1 = new_uids[0] if new_uids else None
        reasons = []
        if target.duration >= 15.0 and new_hits and not old_hits:
            reasons.append("long_segment_recovered")
        if top1 and top1 not in gold:
            reasons.append("new_top1_unlabeled")
        if top1 in sample.tag_fallback_uids and top1 not in sample.curated_uids:
            reasons.append("new_top1_tag_only")
        if old_hits and not new_hits:
            reasons.append("old_hit_lost")
        if not reasons:
            continue

        dispute = {
            "sample_id": sample.sample_id,
            "title": target.title,
            "duration": target.duration,
            "asr_text": " ".join(seg.text for seg in target.asr if seg.text),
            "discourse_tag": sample.discourse_tag,
            "discourse_hint": sample.inferred_hint,
            "curated_uids": sorted(sample.curated_uids),
            "tag_fallback_uids": sorted(sample.tag_fallback_uids),
            "acceptable_uids": sorted(gold),
            "reasons": reasons,
            "M1_old_baseline": _candidates(before),
            "M4_both_fixed": _candidates(after),
        }
        buckets[reasons[0]].append(dispute)

    # Round-robin by reason so a common dispute type cannot crowd out the rest.
    disputes = [
        bucket[i] for i in range(8) for bucket in buckets.values() if i < len(bucket)
    ][:8]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"dataset_hash": dataset_hash, "disputes": disputes}, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    return len(disputes)


async def _cli_main_async(args: argparse.Namespace) -> None:
    cfg = get_settings()
    db_path = args.db or cfg.db_path
    library_packs = cfg.studio_media_root / "videos"
    default_dataset = library_packs if library_packs.is_dir() else cfg.samples_dir
    dataset_path = args.dataset or default_dataset
    group_idx = args.group_index
    if group_idx is None:
        default_group_idx = cfg.studio_media_root / "整理" / "选型组合索引.json"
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

    test_samples = [s for s in samples if split_map.get(s.video_hash) == "test"]
    traces: dict[str, list[EvalOutcome]] = {}
    ablations = await run_ablation_suite(
        store,
        test_samples,
        embedder=embedder,
        task_mode="cross_video",
        split="test",
        concurrency=args.concurrency,
        traces=traces,
    )
    long_segment_metrics = [
        _summarize_outcomes(
            [outcome for outcome in traces[m.variant] if outcome.sample.target_card.duration >= 15],
            m.variant,
            m.task_mode,
            m.split,
        )
        for m in ablations
    ]
    _print_ablation_table("Cross-video test set (all segments)", ablations)
    _print_ablation_table("Cross-video test set (duration >= 15s)", long_segment_metrics)
    if args.dump_disputes is not None:
        count = _dump_disputes(
            args.dump_disputes, traces["M1_old_baseline"], traces["M4_both_fixed"], ds_hash
        )
        print(f"\n[Disputes] {count} segments -> {args.dump_disputes}")

    if not args.run_rsi:
        return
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
    parser.add_argument("--dump-disputes", type=Path, help="Write up to eight disputes as JSON.")
    parser.add_argument("--run-rsi", action="store_true", help="Also run RSI and write its ledger.")
    parser.add_argument("--policy-version", default="rsi-v1", help="Policy version tag.")
    parser.add_argument("--min-support", type=int, default=2, help="Min Dev error count to activate rule.")
    parser.add_argument("--concurrency", type=int, default=8, help="Max concurrent evaluation coroutines.")
    args = parser.parse_args(argv)
    asyncio.run(_cli_main_async(args))


if __name__ == "__main__":
    main()
