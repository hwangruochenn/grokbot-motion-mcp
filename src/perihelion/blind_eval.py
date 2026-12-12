"""Prepare and score the Day 2 pooled blind evaluation."""

from __future__ import annotations

import argparse
import random
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from perihelion.config import PROJECT_ROOT, get_settings
from perihelion.eval_runner import infer_discourse_from_asr
from perihelion.ingest import EmbeddingCacheMiss, create_embedder
from perihelion.router import HybridRouter, RouteQuery
from perihelion.schemas import ChoreographyCard
from perihelion.store import PerihelionStore

M1 = "M1_old_baseline"
M4 = "M4_both_fixed"
RULE = "M4_rule_hint"
GROKBOT = "M4_grokbot_hint"
TOP_K = 20
FINAL_TOP_K = 3
LONG_SEGMENT_SEC = 15.0
MANIFEST_FILE = "manifest_secret.json"
BLIND_FILE = "blind_sheet.json"
VOTES_FILE = "grokbot_votes.json"

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Duration = Annotated[float, Field(strict=True, gt=0.0)]
StructuralScore = Annotated[int, Field(strict=True, ge=0, le=2)]
PairKind = Literal["same_structure_diff_topic", "same_topic_diff_relation"]
PoolStatus = Literal["", "no_good_card_in_pool", "missing_in_library"]
ArmName = Literal["M1_old_baseline", "M4_both_fixed", "M4_rule_hint"]
ArmToken = Literal["arm_A", "arm_B", "arm_C"]


class EvalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SegmentDraft(EvalModel):
    segment_id: NonBlank
    asr_text: str = ""
    duration_sec: Duration | None = None
    rhetorical_type: NonBlank
    contrast_pair_id: NonBlank | None = None
    contrast_pair_kind: PairKind | None = None
    max_materials: int | None = Field(default=None, strict=True, ge=0)
    exclude_card_prefixes: list[NonBlank] = Field(default_factory=list)
    grokbot_hint: str | None = None
    grokbot_discourse_tag: NonBlank | None = None
    prompt_version: NonBlank | None = None

    @field_validator("grokbot_hint")
    @classmethod
    def normalize_hint(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


class SegmentInput(SegmentDraft):
    asr_text: str
    duration_sec: Duration

    @field_validator("asr_text")
    @classmethod
    def require_transcript(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("请填入真实口播台词")
        return value


class InputTemplate(EvalModel):
    instructions: dict[str, str]
    segments: list[SegmentDraft]


class InputFile(EvalModel):
    instructions: dict[str, str] = Field(default_factory=dict)
    segments: list[SegmentInput] = Field(min_length=1)


class SegmentContext(EvalModel):
    segment_id: NonBlank
    asr_text: str
    duration_sec: Duration


class BlindAction(EvalModel):
    clip_sec: float = Field(ge=0.0)
    cue: NonBlank


class BlindCard(EvalModel):
    card_uid: NonBlank
    title: NonBlank
    intent: NonBlank
    duration_sec: float = Field(ge=0.0)
    tags: list[str]
    materials: list[str]
    actions: list[BlindAction] = Field(min_length=1)

    @classmethod
    def from_card(cls, card: ChoreographyCard) -> BlindCard:
        return cls(
            card_uid=card.card_uid,
            title=card.title,
            intent=card.intent,
            duration_sec=card.duration,
            tags=card.tags,
            materials=card.materials,
            actions=[BlindAction(clip_sec=beat.clip_sec, cue=beat.cue) for beat in card.actions],
        )


class ReviewCard(BlindCard):
    score: StructuralScore | None
    notes: str = ""


class ReviewSegment(SegmentContext):
    candidates: list[ReviewCard]
    pool_status: PoolStatus = ""


class BlindSheet(EvalModel):
    instructions: dict[str, str]
    segments: list[ReviewSegment]


class VoteArm(EvalModel):
    arm_token: ArmToken
    candidates: list[BlindCard] = Field(max_length=FINAL_TOP_K)
    selected_card_uid: NonBlank | None
    rationale: str = ""


class VoteSegment(SegmentContext):
    arms: list[VoteArm]


class VoteSheet(EvalModel):
    instructions: dict[str, str]
    segments: list[VoteSegment]


class RankedCard(EvalModel):
    card_uid: NonBlank
    intent_sim: float
    utterance_sim: float
    semantic_score: float
    final_score: float
    structural_bonus: float
    duration_penalty: float
    bandit_theta: float | None
    recency_penalty: float
    memory_bonus: float


class ManifestArm(EvalModel):
    arm_token: ArmToken
    discourse_hint: NonBlank
    discourse_tag: NonBlank
    stage1_top20_uids: list[NonBlank] = Field(max_length=TOP_K)
    top3: list[RankedCard] = Field(max_length=FINAL_TOP_K)

    @model_validator(mode="after")
    def validate_rankings(self) -> ManifestArm:
        stage1 = set(self.stage1_top20_uids)
        final = {card.card_uid for card in self.top3}
        if len(stage1) != len(self.stage1_top20_uids) or len(final) != len(self.top3):
            raise ValueError("候选排名含重复 card_uid")
        if not final <= stage1:
            raise ValueError("Top-3 含不在 Stage 1 Top-20 中的卡")
        return self


class ManifestSegment(SegmentInput):
    rule_hint: NonBlank
    rule_discourse_tag: NonBlank
    arms: dict[ArmName, ManifestArm]

    @model_validator(mode="after")
    def validate_arms(self) -> ManifestSegment:
        expected = {M1, M4, RULE} if self.grokbot_hint else {M1, M4}
        if self.arms.keys() != expected:
            raise ValueError(f"实验组应为 {', '.join(sorted(expected))}")
        _require_unique((arm.arm_token for arm in self.arms.values()), self.segment_id)
        return self


class Manifest(EvalModel):
    seed: int
    db_path: str
    embedding_model: str
    embedding_dim: int
    segments: list[ManifestSegment] = Field(min_length=1)


def _require_unique(values: Iterable[str], label: str) -> set[str]:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"{label} 含重复标识 {value!r}")
        seen.add(value)
    return seen


def _write_json(path: Path, model: EvalModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")


def init_template(out: Path) -> None:
    types = (
        "steps",
        "steps",
        "selection",
        "composition",
        "pain",
        "pain",
        "hook",
        "contrast",
        "composition",
        "summary",
        "hook",
        "steps",
        "contrast",
        "pain",
        "summary",
        "composition",
    )
    pairs: dict[int, tuple[str, PairKind]] = {
        0: ("pair_01", "same_structure_diff_topic"),
        2: ("pair_02", "same_topic_diff_relation"),
        4: ("pair_03", "same_structure_diff_topic"),
    }
    examples = (
        ("先把杯子温一下，再绕圈注水，最后等咖啡滴完再拿走滤杯。", 8.0),
        ("先拍下旧零件的位置，再逐个松开卡扣，最后按照片把新零件装回去。", 9.5),
    )
    segments = []
    for index, rhetorical_type in enumerate(types):
        pair_id, pair_kind = pairs.get(index - index % 2, (None, None))
        text, duration = examples[index] if index < len(examples) else ("", None)
        segments.append(
            SegmentDraft(
                segment_id=f"seg_{index + 1:02d}",
                asr_text=text,
                duration_sec=duration,
                rhetorical_type=rhetorical_type,
                contrast_pair_id=pair_id,
                contrast_pair_kind=pair_kind,
            )
        )
    _write_json(
        out,
        InputTemplate(
            instructions={
                "dataset": "填入 15–20 段真实口播，覆盖不同修辞和至少一段 ≥15 秒口播。前两条是示例，请替换。",
                "segment_id / asr_text / duration_sec": "唯一段落 ID、真实口播原文、实测段长（秒）。",
                "rhetorical_type": "人工切片标签，如 hook / pain / contrast / steps / composition / summary。",
                "contrast_pair_id / contrast_pair_kind": "同对段落共用 ID 和类型。pair_02 可用无人机淘汰与无人机部件组装。",
                "max_materials / exclude_card_prefixes": "可选素材槽位上限与排除前缀列表，对所有组统一应用。",
                "grokbot_hint / grokbot_discourse_tag / prompt_version": "可选，填写缓存的去题材改写、修辞标签和改写 Prompt 版本。",
            },
            segments=segments,
        ),
    )


def _make_queries(
    segment: SegmentInput, rule_tag: str, rule_hint: str
) -> dict[ArmName, RouteQuery]:
    baseline = RouteQuery(
        asr_text=segment.asr_text,
        duration_sec=segment.duration_sec,
        discourse_hint=segment.grokbot_hint or rule_hint,
        discourse_tag=(segment.grokbot_discourse_tag or rule_tag)
        if segment.grokbot_hint
        else rule_tag,
        max_materials=segment.max_materials,
        exclude_card_prefixes=segment.exclude_card_prefixes,
        top_k=TOP_K,
        final_top_k=FINAL_TOP_K,
        strict_duration_filter=True,
    )
    fixed = baseline.model_copy(update={"strict_duration_filter": False})
    queries: dict[ArmName, RouteQuery] = {M1: baseline, M4: fixed}
    if segment.grokbot_hint:
        queries[RULE] = fixed.model_copy(
            update={"discourse_hint": rule_hint, "discourse_tag": rule_tag}
        )
    return queries


def prepare(input_path: Path, out_dir: Path, db_path: Path, seed: int, *, warm_cache: bool) -> None:
    inputs = InputFile.model_validate_json(input_path.read_text(encoding="utf-8-sig"))
    _require_unique((segment.segment_id for segment in inputs.segments), str(input_path))
    if not db_path.is_file():
        raise ValueError(f"卡库不存在：{db_path}")

    db_path = db_path.resolve()
    settings = get_settings().model_copy(update={"db_path": db_path})
    embedder = create_embedder(settings, cache_only=not warm_cache)
    store = PerihelionStore(db_path, embed_dim=embedder.dim)
    routers = {
        name: HybridRouter(
            store, embedder, intent_weight=0.88, utterance_weight=0.12, structural_weight=weight
        )
        for name, weight in ((M1, 0.12), (M4, 0.04))
    }
    manifest_segments = []
    blind_sheet = BlindSheet(
        instructions={
            "score": "2 = 保留核心动作顺序，换素材或微调节奏即可。1 = 需重排关键动作或删改核心元素。0 = 表达了另一种关系。",
            "notes": "配色、个人风格或素材缺失写在备注里，结构分只按动作能否表达目标关系填写。",
            "pool_status": "池中全无 2 分卡可标 no_good_card_in_pool。独立查库确认缺少对应动效后才标 missing_in_library。",
        },
        segments=[],
    )
    votes = VoteSheet(
        instructions={
            "vote": "每次只给同一个 Grokbot 一段口播和一个匿名组的候选，保持候选顺序，所有组用同一套选择 Prompt。",
            "selection_prompt": "给定一段口播原文、段长及按序列出的动效候选，请选出最能复用核心动作顺序、表达口播内部关系的一张卡。"
            "只在所给候选中选择，输出 selected_card_uid 和简短 rationale。放弃时 selected_card_uid 写 null。",
            "selected_card_uid / rationale": "选择该组的一张卡，回填其 card_uid 和理由。漏选或放弃时保留 null。",
        },
        segments=[],
    )
    prepared_queries = []
    for segment in inputs.segments:
        rule_tag, rule_hint = infer_discourse_from_asr(segment.asr_text.strip())
        rule_hint = rule_hint.strip()
        queries = _make_queries(segment, rule_tag, rule_hint)
        prepared_queries.append((segment, rule_tag, rule_hint, queries))

    if settings.embed_api_key.strip():
        texts = dict.fromkeys(
            text
            for _, _, _, queries in prepared_queries
            for query in queries.values()
            for text in (query.resolved_intent_text(), query.resolved_utterance_text())
        )
        try:
            embedder.embed_batch(list(texts))
        except EmbeddingCacheMiss as exc:
            raise ValueError(
                f"{exc}（{db_path.parent / 'embed_cache.db'}）。可用已有缓存，或加 --warm-cache 填充。"
            ) from exc

    rng = random.Random(seed)
    for segment, rule_tag, rule_hint, queries in prepared_queries:
        tokens: list[ArmToken] = ["arm_A", "arm_B", "arm_C"][: len(queries)]
        rng.shuffle(tokens)
        manifest_arms: dict[ArmName, ManifestArm] = {}
        vote_arms = []
        pool: dict[str, BlindCard] = {}
        for (name, query), token in zip(queries.items(), tokens, strict=True):
            router = routers[M1 if name == M1 else M4]
            stage1 = router.retrieve_stage1(query)
            top3 = router.route(query, explore=False, use_bandit=False, use_memory=False)
            manifest_arms[name] = ManifestArm(
                arm_token=token,
                discourse_hint=query.discourse_hint,
                discourse_tag=query.discourse_tag,
                stage1_top20_uids=[hit.card.card_uid for hit in stage1],
                top3=[
                    RankedCard(
                        card_uid=hit.card.card_uid,
                        **hit.model_dump(
                            exclude={"card", "disambiguation_note"},
                        ),
                    )
                    for hit in top3
                ],
            )
            cards = [BlindCard.from_card(hit.card) for hit in top3]
            pool.update((card.card_uid, card) for card in cards)
            vote_arms.append(VoteArm(arm_token=token, candidates=cards, selected_card_uid=None))

        manifest_segments.append(
            ManifestSegment(
                **segment.model_dump(),
                rule_hint=rule_hint,
                rule_discourse_tag=rule_tag,
                arms=manifest_arms,
            )
        )
        context = segment.model_dump(include={"segment_id", "asr_text", "duration_sec"})
        pool_uids = sorted(pool)
        rng.shuffle(pool_uids)
        blind_sheet.segments.append(
            ReviewSegment(
                **context,
                candidates=[ReviewCard(**pool[uid].model_dump(), score=None) for uid in pool_uids],
            )
        )
        votes.segments.append(
            VoteSegment(
                **context,
                arms=sorted(vote_arms, key=lambda arm: arm.arm_token),
            )
        )

    _write_json(
        out_dir / MANIFEST_FILE,
        Manifest(
            seed=seed,
            db_path=str(db_path),
            embedding_dim=embedder.dim,
            embedding_model=settings.embed_model
            if settings.embed_api_key.strip()
            else "feature_hashing",
            segments=manifest_segments,
        ),
    )
    _write_json(out_dir / BLIND_FILE, blind_sheet)
    _write_json(out_dir / VOTES_FILE, votes)


@dataclass(frozen=True)
class ArmReview:
    top3: list[ReviewCard]
    vote: VoteArm
    stage1_missed_good: bool

    @property
    def best_score(self) -> int:
        return max((card.score or 0 for card in self.top3), default=0)

    @property
    def selected_score(self) -> int:
        return next(
            (card.score or 0 for card in self.top3 if card.card_uid == self.vote.selected_card_uid),
            0,
        )

    @property
    def missed_good(self) -> bool:
        return self.best_score == 2 and self.selected_score < 2


@dataclass(frozen=True)
class SegmentReview:
    segment: ManifestSegment
    pool_status: PoolStatus
    arms: dict[str, ArmReview]


def _load_reviews(directory: Path) -> tuple[Manifest, list[SegmentReview], list[str]]:
    manifest = Manifest.model_validate_json(
        (directory / MANIFEST_FILE).read_text(encoding="utf-8-sig")
    )
    sheet = BlindSheet.model_validate_json((directory / BLIND_FILE).read_text(encoding="utf-8-sig"))
    votes = VoteSheet.model_validate_json((directory / VOTES_FILE).read_text(encoding="utf-8-sig"))
    ids = _require_unique((segment.segment_id for segment in manifest.segments), MANIFEST_FILE)
    for source, entries in ((BLIND_FILE, sheet.segments), (VOTES_FILE, votes.segments)):
        actual = _require_unique((entry.segment_id for entry in entries), source)
        if actual != ids:
            raise ValueError(
                f"{source} 段落 ID 不匹配。缺少 {sorted(ids - actual)}，多出 {sorted(actual - ids)}"
            )

    sheet_by_id = {entry.segment_id: entry for entry in sheet.segments}
    votes_by_id = {entry.segment_id: entry for entry in votes.segments}
    errors: list[str] = []
    warnings: list[str] = []
    reviews = []
    for segment in manifest.segments:
        sid = segment.segment_id
        review = sheet_by_id[sid]
        vote = votes_by_id[sid]
        for entry in (review, vote):
            if (entry.asr_text, entry.duration_sec) != (segment.asr_text, segment.duration_sec):
                errors.append(f"{sid}：口播原文或时长与底稿不一致")

        pool = _require_unique((card.card_uid for card in review.candidates), f"{sid} 盲评池")
        expected_pool = {card.card_uid for arm in segment.arms.values() for card in arm.top3}
        if pool != expected_pool:
            errors.append(
                f"{sid}：盲评池缺少 {sorted(expected_pool - pool)}，多出 {sorted(pool - expected_pool)}"
            )
        tokens = _require_unique((arm.arm_token for arm in vote.arms), f"{sid} 投票组")
        if tokens != {arm.arm_token for arm in segment.arms.values()}:
            errors.append(f"{sid}：投票组 token 与底稿不一致")

        unscored = [card.card_uid for card in review.candidates if card.score is None]
        if unscored:
            errors.append(f"{sid}：未打分的卡 {', '.join(unscored)}")
        good_uids = {card.card_uid for card in review.candidates if card.score == 2}
        if review.pool_status and good_uids:
            errors.append(f"{sid}：盲评池有 2 分卡，pool_status 应留空")
        scored_by_uid = {card.card_uid: card for card in review.candidates}
        vote_by_token = {arm.arm_token: arm for arm in vote.arms}
        arms: dict[str, ArmReview] = {}
        for name, arm in segment.arms.items():
            ballot = vote_by_token.get(arm.arm_token)
            if ballot is None:
                continue
            top_uids = [card.card_uid for card in arm.top3]
            label = f"{sid} / {ballot.arm_token}"
            if [card.card_uid for card in ballot.candidates] != top_uids:
                errors.append(f"{label}：投票候选或顺序与底稿 Top-3 不一致")
            for card in ballot.candidates:
                reviewed = scored_by_uid.get(card.card_uid)
                if reviewed and card.model_dump() != reviewed.model_dump(
                    exclude={"score", "notes"}
                ):
                    errors.append(f"{label}：卡 {card.card_uid} 的展示内容与盲评池不一致")
            if ballot.selected_card_uid is None:
                if top_uids:
                    warnings.append(f"{label}：selected_card_uid 为 null，按未选计入分母")
            elif ballot.selected_card_uid not in top_uids:
                errors.append(f"{label}：实选 {ballot.selected_card_uid} 不在该组 Top-3")

            other_good = good_uids.difference(top_uids)
            arms[name] = ArmReview(
                top3=[scored_by_uid[uid] for uid in top_uids if uid in scored_by_uid],
                vote=ballot,
                stage1_missed_good=not other_good.isdisjoint(arm.stage1_top20_uids),
            )
        if segment.grokbot_hint and M4 in arms:
            arms[GROKBOT] = arms[M4]
        pool_status = review.pool_status or ("" if good_uids else "no_good_card_in_pool")
        reviews.append(SegmentReview(segment=segment, pool_status=pool_status, arms=arms))

    if errors:
        raise ValueError("\n".join(["完整性校验失败", *errors, *warnings]))
    return manifest, reviews, warnings


def _rate(numerator: float, denominator: int) -> str:
    return f"{numerator / denominator:.1%}" if denominator else "—"


def _metrics_table(reviews: Sequence[SegmentReview], names: Sequence[str]) -> list[str]:
    lines = [
        "| 实验组 | 段数 | Good@3 | Grokbot 选中可用率 | 有好卡却选错率 | Trash@3 | 零候选 | 不足 3 张 | Stage 1 好卡未进 Top-3 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in names:
        arms = [review.arms[name] for review in reviews if name in review.arms]
        total = len(arms)
        good = sum(arm.best_score == 2 for arm in arms)
        selected_good = sum(arm.selected_score == 2 for arm in arms)
        missed_good = sum(arm.missed_good for arm in arms)
        trash = [
            sum(card.score == 0 for card in arm.top3) / len(arm.top3) for arm in arms if arm.top3
        ]
        zero = sum(not arm.top3 for arm in arms)
        short = sum(len(arm.top3) < FINAL_TOP_K for arm in arms)
        rerank_misses = sum(arm.stage1_missed_good for arm in arms)
        lines.append(
            f"| {name} | {total} | {_rate(good, total)} | {_rate(selected_good, total)} | "
            f"{_rate(missed_good, good)} | {_rate(sum(trash), len(trash))} | {zero} | {short} | "
            f"{_rate(rerank_misses, total)} |"
        )
    return lines


def _win_tie_loss(deltas: Sequence[int]) -> str:
    return f"{sum(d > 0 for d in deltas)} / {deltas.count(0)} / {sum(d < 0 for d in deltas)}"


def _paired_table(reviews: Sequence[SegmentReview], *, has_hints: bool) -> list[str]:
    lines = [
        "| 对照（左组 vs 右组） | 配对段数 | Grokbot 实选 Win / Tie / Loss | Top-3 最高分 Win / Tie / Loss |",
        "| --- | ---: | ---: | ---: |",
    ]
    pairs = [(M4, M1)]
    if has_hints:
        pairs.append((GROKBOT, RULE))
    for left, right in pairs:
        arms = [
            (review.arms[left], review.arms[right])
            for review in reviews
            if left in review.arms and right in review.arms
        ]
        selected = _win_tie_loss([a.selected_score - b.selected_score for a, b in arms])
        best = _win_tie_loss([a.best_score - b.best_score for a, b in arms])
        lines.append(f"| {left} vs {right} | {len(arms)} | {selected} | {best} |")
    return lines


def _cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace("\n", " ")


def _contrast_pairs(reviews: Sequence[SegmentReview], names: Sequence[str]) -> list[str]:
    pairs: dict[str, list[SegmentReview]] = defaultdict(list)
    for review in reviews:
        if review.segment.contrast_pair_id:
            pairs[review.segment.contrast_pair_id].append(review)
    if not pairs:
        return ["未标记对照样例。"]

    lines = [
        "每组单元格为 Top-3 最高分 / Grokbot 实选分，`未选` 表示实选为空。",
        "",
        "| 对照 ID | 类型 | 口播段落 | 修辞 | 候选池状态 | " + " | ".join(names) + " |",
        "| --- | --- | --- | --- | --- |" + " ---: |" * len(names),
    ]
    for pair_id, members in pairs.items():
        for review in members:
            segment = review.segment
            row = [
                pair_id,
                segment.contrast_pair_kind or "—",
                segment.segment_id,
                segment.rhetorical_type,
                review.pool_status or "—",
            ]
            for name in names:
                arm = review.arms.get(name)
                if arm is None:
                    row.append("—")
                else:
                    selected = (
                        str(arm.selected_score)
                        if arm.vote.selected_card_uid is not None
                        else "未选"
                    )
                    row.append(f"{arm.best_score} / {selected}")
            lines.append("| " + " | ".join(_cell(value) for value in row) + " |")
    return lines


def _case_details(review: SegmentReview, observation: str) -> list[str]:
    segment = review.segment
    return [
        f"#### {_cell(segment.segment_id)} · {segment.duration_sec:g} 秒",
        "",
        *[f"> {line.replace('<', '&lt;')}" for line in segment.asr_text.splitlines()],
        "",
        f"{observation}。候选池状态 {_cell(review.pool_status or '未标记')}。",
        "",
        "| 实验组 | Top-3（按提供顺序，卡 ID / 盲评分 / 人工备注） | Grokbot 实选 / 盲评分 | Grokbot 理由 | 诊断 |",
        "| --- | --- | --- | --- | --- |",
        *[_case_row(name, review.arms[name], review.pool_status) for name in segment.arms],
        "",
    ]


def _case_row(name: str, arm: ArmReview, pool_status: PoolStatus) -> str:
    cards = [" / ".join((card.card_uid, str(card.score), card.notes or "—")) for card in arm.top3]
    picked = (
        f"{arm.vote.selected_card_uid} / {arm.selected_score}"
        if arm.vote.selected_card_uid
        else "未选"
    )
    if arm.missed_good:
        diagnosis = "有 2 分候选，实选未命中"
    elif arm.best_score == 2:
        diagnosis = "实选命中 2 分卡"
    elif arm.stage1_missed_good:
        diagnosis = "已知 2 分卡停在 Stage 1，可检查精排"
    elif not pool_status:
        diagnosis = "Stage 1 未召回盲评池中的 2 分卡"
    elif pool_status == "missing_in_library":
        diagnosis = "独立查库确认缺少对应动效"
    else:
        diagnosis = "盲评池无 2 分卡"
    return (
        f"| {name} | {_cell('；'.join(cards) or '无候选')} | {_cell(picked)} | "
        f"{_cell(arm.vote.rationale or '—')} | {diagnosis} |"
    )


def _cases(reviews: Sequence[SegmentReview]) -> list[str]:
    improved: list[str] = []
    regressed: list[str] = []
    wrong_pick: list[str] = []
    for review in reviews:
        old, new = review.arms[M1], review.arms[M4]
        selected_delta = new.selected_score - old.selected_score
        best_delta = new.best_score - old.best_score
        change = f"M4 相对 M1 的实选分 {selected_delta:+d}，Top-3 最高分 {best_delta:+d}"
        if max(selected_delta, best_delta) > 0:
            improved.extend(_case_details(review, change))
        if min(selected_delta, best_delta) < 0:
            regressed.extend(_case_details(review, change))
        missed = [name for name in review.segment.arms if review.arms[name].missed_good]
        if missed:
            wrong_pick.extend(_case_details(review, "有 2 分卡却未选中的组为 " + "、".join(missed)))
    return [
        "### M4 明显改善",
        "",
        *(improved or ["无。", ""]),
        "### M4 退化",
        "",
        *(regressed or ["无。", ""]),
        "### 有好卡却选错",
        "",
        *(wrong_pick or ["无。", ""]),
    ]


def score(directory: Path, report_path: Path) -> str:
    manifest, reviews, warnings = _load_reviews(directory)
    has_hints = any(GROKBOT in review.arms for review in reviews)
    names = (M1, M4, RULE, GROKBOT) if has_hints else (M1, M4)
    overall = _metrics_table(reviews, names)
    paired = _paired_table(reviews, has_hints=has_hints)
    long_reviews = [review for review in reviews if review.segment.duration_sec >= LONG_SEGMENT_SEC]
    no_good = [
        review.segment.segment_id
        for review in reviews
        if review.pool_status == "no_good_card_in_pool"
    ]
    missing = [
        review.segment.segment_id
        for review in reviews
        if review.pool_status == "missing_in_library"
    ]
    report = [
        "# Day 2 真实口播盲测",
        "",
        (
            f"共 {len(reviews)} 段，随机种子 {manifest.seed}，embedding 为 "
            f"{manifest.embedding_model}（{manifest.embedding_dim} 维）。"
        ),
        "",
        "## 各实验组总表",
        "",
        *overall,
        "",
        "- Good@3、选中可用率和 Stage 1 诊断以该组评测段数为分母。有好卡却选错率以该组有 2 分候选的段数为分母。",
        "- Trash@3 先计算每个非空候选池的 0 分卡占比，再按段平均。不足 3 张包含零候选段。",
        "- Stage 1 诊断只使用其他组展示过的 2 分卡。命中该组 Top-20 但未进入 Top-3 的段落计一次。",
        "- Hint 对照仅覆盖提供 Grokbot 改写的段落。该子集的 M4_grokbot_hint 复用 M4_both_fixed 的候选和实选。",
        "- M1 与 M4 对同一段使用相同的 hint/tag。有缓存改写时使用 Grokbot hint，缺少 Grokbot tag 时沿用规则 tag。",
        "",
        "## 配对胜负",
        "",
        *paired,
        "",
        "实选为空和空 Top-3 在对应胜负比较中按 0 分计。改善与退化按实选分、Top-3 最高分的变动分别判断。",
        "",
        "## 长段切片（≥15 秒）",
        "",
        *_metrics_table(long_reviews, names),
        "",
        "## 对照样例",
        "",
        *_contrast_pairs(reviews, names),
        "",
        "## 候选池状态",
        "",
        f"- 候选中无合适卡（{len(no_good)} 段） {'、'.join(map(_cell, no_good)) or '—'}",
        f"- 独立查库确认缺动效（{len(missing)} 段） {'、'.join(map(_cell, missing)) or '—'}",
        "",
        "## 典型案例归因",
        "",
        *_cases(reviews),
    ]
    if warnings:
        report.extend(["## 投票校验提示", "", *[f"- {_cell(warning)}" for warning in warnings], ""])
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(report), encoding="utf-8")

    summary = [*overall, "", *paired]
    if warnings:
        summary.extend(["", *warnings])
    return "\n".join(summary)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init_args = commands.add_parser("init-template", help="生成口播输入模板")
    init_args.add_argument("--out", type=Path, required=True)
    prepare_args = commands.add_parser("prepare", help="生成揭盲底稿及两份盲评表")
    prepare_args.add_argument("--input", type=Path, required=True)
    prepare_args.add_argument("--out-dir", type=Path, required=True)
    prepare_args.add_argument("--db", type=Path, default=PROJECT_ROOT / "data" / "perihelion.db")
    prepare_args.add_argument("--seed", type=int, default=42)
    prepare_args.add_argument(
        "--warm-cache", action="store_true", help="允许配置的 embedding 服务填充缺失向量"
    )
    score_args = commands.add_parser("score", help="核对填报内容并生成评测报告")
    score_args.add_argument("--dir", type=Path, required=True)
    score_args.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "init-template":
            init_template(args.out)
            print(f"已生成口播模板：{args.out}")
        elif args.command == "prepare":
            prepare(args.input, args.out_dir, args.db, args.seed, warm_cache=args.warm_cache)
            print(f"已生成三份评测文件：{args.out_dir}")
        else:
            report_path = args.out or args.dir / "report.md"
            print(score(args.dir, report_path))
            print(f"\n报告已保存：{report_path}")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
