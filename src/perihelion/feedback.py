"""Implicit edit-diff preference mining, Bandit posterior updates & episodic memory writer.

Day 8 deliverable:
- Compares Agent `draft_cards` vs Creator exported `final_cards` via temporal overlap
- Extracts 4-tier implicit preference signals (`kept` / `tweaked` / `replaced` / `deleted`)
- Updates Contextual Bandit `Beta(alpha, beta)` posteriors & writes `edit_diff` contrastive memories
- Supports `event_id` idempotency and `session_only` isolation against one-off style pollution
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from perihelion.ingest import HashingTextEmbedder, TextEmbedder
from perihelion.schemas import AsrSegment, PlannedCard
from perihelion.store import EpisodicMemory, PerihelionStore

DiffSignal = Literal["kept", "tweaked", "replaced", "deleted"]
EditReason = Literal["style_preference", "missing_material", "timing_fix", "other"]

_TWEAK_TOLERANCE_SEC = 0.15
_MIN_OVERLAP_RATIO = 0.40


class CardDiffAction(BaseModel):
    """Single card-level preference signal parsed from draft vs final timeline."""

    draft_index: int = Field(ge=0)
    discourse_tag: str
    signal: DiffSignal
    draft_card_uid: str
    final_card_uid: str | None = None
    delta_alpha: float = 0.0
    delta_beta: float = 0.0
    memory_id: str | None = None
    note: str = ""


class FeedbackDiffRequest(BaseModel):
    """Payload submitted when a creator exports a finished timeline from Overlay Studio."""

    model_config = ConfigDict(str_strip_whitespace=True)

    event_id: str = Field(min_length=1, description="客户端幂等事件 ID，重复重放不会二次累加权重")
    draft_cards: list[PlannedCard] = Field(default_factory=list)
    final_cards: list[PlannedCard] = Field(default_factory=list)
    asr_segments: list[AsrSegment] = Field(default_factory=list)
    edit_reason: EditReason = Field(
        default="style_preference",
        description="修改原因上下文：若为 missing_material（临时缺素材），不将原卡永久标为负样本",
    )
    session_only: bool = Field(
        default=False,
        description="若为 True，仅解析统计本次修改而不写入全局长期 Bandit 权重与错题库",
    )


class FeedbackDiffResult(BaseModel):
    """Structured summary of implicit feedback updates."""

    event_id: str
    idempotent_replay: bool = False
    session_only: bool = False
    kept_count: int = 0
    tweaked_count: int = 0
    replaced_count: int = 0
    deleted_count: int = 0
    card_replace_rate: float = Field(
        default=0.0,
        description="选卡替换/删除比例 (replaced + deleted) / total",
    )
    human_edit_rate: float = Field(
        default=0.0,
        description="总人工返工比例 (replaced + deleted + tweaked) / total",
    )
    created_memory_ids: list[str] = Field(default_factory=list)
    actions: list[CardDiffAction] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PreparedFeedback:
    result: FeedbackDiffResult
    memories: list[tuple[EpisodicMemory, Sequence[float]]]
    final_tags: dict[int, str]


def _interval_overlap_ratio(a: PlannedCard, b: PlannedCard) -> float:
    overlap = max(0.0, min(a.end, b.end) - max(a.start, b.start))
    if overlap <= 0.0:
        return 0.0
    min_dur = min(max(a.end - a.start, 1e-6), max(b.end - b.start, 1e-6))
    return overlap / min_dur


def _is_timing_tweaked(draft: PlannedCard, final: PlannedCard) -> bool:
    if abs(draft.start - final.start) > _TWEAK_TOLERANCE_SEC:
        return True
    if abs(draft.end - final.end) > _TWEAK_TOLERANCE_SEC:
        return True
    if len(draft.beats) != len(final.beats):
        return True
    return any(
        abs(db.trigger_sec - fb.trigger_sec) > _TWEAK_TOLERANCE_SEC
        for db, fb in zip(draft.beats, final.beats, strict=True)
    )


def _extract_window_utterance(
    start: float,
    end: float,
    asr_segments: Sequence[AsrSegment],
) -> str:
    texts = [
        seg.text
        for seg in asr_segments
        if seg.text and min(end, seg.end) > max(start, seg.start)
    ]
    return " ".join(texts).strip()


class FeedbackLearner:
    """Implicit Diff parser updating Bandit posteriors & contrastive episodic memories."""

    def __init__(
        self,
        store: PerihelionStore,
        embedder: TextEmbedder | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder or HashingTextEmbedder(dim=store.embed_dim)

    def process_diff(
        self,
        req: FeedbackDiffRequest,
        *,
        prepared: PreparedFeedback | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> FeedbackDiffResult:
        """Idempotently parse `draft_cards` vs `final_cards` and update long-term policy state."""
        cached_json = self.store.get_feedback_event(req.event_id, connection=connection)
        if cached_json is not None:
            prev = FeedbackDiffResult.model_validate_json(cached_json)
            return prev.model_copy(update={"idempotent_replay": True})

        prepared = prepared or self.prepare_diff(req)
        result = prepared.result
        transaction = nullcontext(connection) if connection is not None else self.store.transaction()
        with transaction as conn:
            # Recheck under the write lock. Requests may have prepared the same event concurrently.
            cached_json = self.store.get_feedback_event(req.event_id, connection=conn)
            if cached_json is not None:
                prev = FeedbackDiffResult.model_validate_json(cached_json)
                return prev.model_copy(update={"idempotent_replay": True})
            if not result.session_only:
                for action in result.actions:
                    if action.delta_beta:
                        self.store.update_bandit_arm(
                            action.discourse_tag, action.draft_card_uid,
                            delta_beta=action.delta_beta, connection=conn,
                        )
                    if action.delta_alpha and action.final_card_uid is not None:
                        final_tag = (
                            prepared.final_tags[action.draft_index]
                            if action.signal == "replaced" else action.discourse_tag
                        )
                        self.store.update_bandit_arm(
                            final_tag, action.final_card_uid, delta_alpha=action.delta_alpha,
                            accepts_inc=1, connection=conn,
                        )
                for memory, vector in prepared.memories:
                    self.store.upsert_memory(memory, trigger_vec=vector, connection=conn)
            self.store.save_feedback_event(
                req.event_id, session_only=result.session_only, result_json=result.model_dump_json(),
                connection=conn,
            )
        return result

    def prepare_diff(self, req: FeedbackDiffRequest) -> PreparedFeedback:
        """Resolve card labels and remote embeddings before opening a write transaction."""
        matched_final_indices: set[int] = set()
        actions: list[CardDiffAction] = []
        memories: list[tuple[EpisodicMemory, Sequence[float]]] = []
        final_tags: dict[int, str] = {}
        kept = tweaked = replaced = deleted = 0

        for d_idx, draft in enumerate(req.draft_cards):
            best_f_idx: int | None = None
            best_ratio = 0.0
            for f_idx, final in enumerate(req.final_cards):
                if f_idx in matched_final_indices:
                    continue
                ratio = _interval_overlap_ratio(draft, final)
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_f_idx = f_idx

            tag = draft.discourse_tag or "general"

            if best_f_idx is None or best_ratio < _MIN_OVERLAP_RATIO:
                deleted += 1
                actions.append(
                    CardDiffAction(
                        draft_index=d_idx,
                        discourse_tag=tag,
                        signal="deleted",
                        draft_card_uid=draft.card_uid,
                        delta_beta=1.0,
                        note="创作者删除了该段动效卡",
                    )
                )
                continue

            matched_final_indices.add(best_f_idx)
            final_card = req.final_cards[best_f_idx]
            final_tags[d_idx] = final_card.discourse_tag or tag

            if final_card.card_uid == draft.card_uid:
                if _is_timing_tweaked(draft, final_card):
                    tweaked += 1
                    d_alpha = 0.5
                    sig: DiffSignal = "tweaked"
                    note = "保留选卡，人工微调了起止区间或内部子节拍"
                else:
                    kept += 1
                    d_alpha = 1.0
                    sig = "kept"
                    note = "原样采纳选卡与时间轴节拍"

                actions.append(
                    CardDiffAction(
                        draft_index=d_idx,
                        discourse_tag=tag,
                        signal=sig,
                        draft_card_uid=draft.card_uid,
                        final_card_uid=final_card.card_uid,
                        delta_alpha=d_alpha,
                        note=note,
                    )
                )
            else:
                replaced += 1
                mem_id: str | None = None
                utterance = _extract_window_utterance(draft.start, draft.end, req.asr_segments)
                trigger_txt = utterance or f"{tag} [{draft.start:.1f}s-{draft.end:.1f}s]"

                old_spec = self.store.get_card(draft.card_uid)
                new_spec = self.store.get_card(final_card.card_uid)
                old_label = f"{draft.card_uid}({old_spec.title})" if old_spec else draft.card_uid
                new_label = (
                    f"{final_card.card_uid}({new_spec.title})" if new_spec else final_card.card_uid
                )
                rule_note = (
                    f"近期人工换卡纠错[{tag}]：语境「{trigger_txt[:36]}」下勿选 {old_label}，"
                    f"创作者更偏好 {new_label}"
                )

                is_temp_shortage = req.edit_reason == "missing_material"
                d_beta = 0.0 if is_temp_shortage else 1.5
                d_alpha = 0.5 if is_temp_shortage else 1.5

                if not req.session_only and not is_temp_shortage:
                    mem_id = f"diff_{req.event_id}_{d_idx}"
                    memory = EpisodicMemory(
                        mem_id=mem_id,
                        mem_type="edit_diff",
                        trigger_text=trigger_txt,
                        rejected_card_uid=draft.card_uid,
                        chosen_card_uid=final_card.card_uid,
                        rule_note=rule_note,
                        active=True,
                    )
                    memories.append((memory, self.embedder.embed(trigger_txt)))

                actions.append(
                    CardDiffAction(
                        draft_index=d_idx,
                        discourse_tag=tag,
                        signal="replaced",
                        draft_card_uid=draft.card_uid,
                        final_card_uid=final_card.card_uid,
                        delta_alpha=d_alpha,
                        delta_beta=d_beta,
                        memory_id=mem_id,
                        note=rule_note,
                    )
                )

        total_draft = len(req.draft_cards)
        replace_rate = round((replaced + deleted) / total_draft, 4) if total_draft > 0 else 0.0
        edit_rate = (
            round((replaced + deleted + tweaked) / total_draft, 4) if total_draft > 0 else 0.0
        )
        result = FeedbackDiffResult(
            event_id=req.event_id,
            idempotent_replay=False,
            session_only=req.session_only,
            kept_count=kept,
            tweaked_count=tweaked,
            replaced_count=replaced,
            deleted_count=deleted,
            card_replace_rate=replace_rate,
            human_edit_rate=edit_rate,
            created_memory_ids=[memory.mem_id for memory, _ in memories],
            actions=actions,
        )
        return PreparedFeedback(result=result, memories=memories, final_tags=final_tags)
