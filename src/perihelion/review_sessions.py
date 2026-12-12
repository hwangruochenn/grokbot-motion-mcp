"""Shared review-session rules for FastAPI and MCP."""

from __future__ import annotations

import sqlite3
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, computed_field, model_validator

from perihelion.feedback import EditReason, FeedbackDiffRequest, FeedbackDiffResult, FeedbackLearner
from perihelion.router import CandidateCard, HybridRouter, RouteQuery
from perihelion.schemas import AsrSegment, ChoreographyCard, DiscourseTag, PlannedCard
from perihelion.store import PerihelionStore
from perihelion.studio_media import CardMedia, resolve_card_media


class ReviewNotFound(ValueError):
    pass


class ReviewConflict(ValueError):
    pass


class ReviewInputError(ValueError):
    pass


class ReviewSegmentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    segment_index: int = Field(ge=0)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    asr_text: str = Field(min_length=1)
    discourse_hint: str = ""
    discourse_tag: DiscourseTag = "general"
    draft_card_uid: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def check_duration(self) -> ReviewSegmentInput:
        if self.end <= self.start:
            raise ValueError("段落 end 必须大于 start")
        return self


class ReviewCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    segments: list[ReviewSegmentInput] = Field(min_length=1, max_length=120)
    rerank: bool = True

    @model_validator(mode="after")
    def check_segment_order(self) -> ReviewCreateRequest:
        ordered = sorted(self.segments, key=lambda segment: segment.segment_index)
        if len({segment.segment_index for segment in ordered}) != len(ordered):
            raise ValueError("segment_index 不可重复")
        for previous, current in pairwise(ordered):
            if current.start < previous.end:
                raise ValueError("按 segment_index 排列的口播段落不可重叠或倒序")
        return self


class ReviewCard(CardMedia):
    card: ChoreographyCard


class ReviewCandidate(CandidateCard, CardMedia):
    pass


class ReviewSegment(ReviewSegmentInput):
    candidates: list[ReviewCandidate]
    draft_origin: Literal["grokbot", "top1"]
    draft_card: ReviewCard | None = None
    selected_card_uid: str | None = None
    duration_filter_relaxed: bool = False

    def find_card(self, uid: str) -> ReviewCard:
        for candidate in self.candidates:
            if candidate.card.card_uid == uid:
                return ReviewCard.model_validate(candidate.model_dump())
        if self.draft_card is not None and self.draft_card.card.card_uid == uid:
            return self.draft_card
        raise ReviewInputError(f"卡片 {uid} 不在段落 {self.segment_index} 的候选或初选中")


class ReviewSessionCreated(BaseModel):
    session_id: str

    @computed_field
    @property
    def review_url(self) -> str:
        return f"http://127.0.0.1:8000/studio?session={self.session_id}"


class ReviewSessionSummary(ReviewSessionCreated):
    title: str
    status: Literal["draft", "finalized"]
    segment_count: int
    selected_count: int
    created_at: str
    updated_at: str


class ReviewDraftSelection(BaseModel):
    segment_index: int = Field(ge=0)
    selected_card_uid: str | None = Field(min_length=1)


class ReviewFinalChoice(BaseModel):
    segment_index: int = Field(ge=0)
    final_card_uid: str = Field(min_length=1)
    adaptation_note: str = Field(default="", max_length=2000)


class ReviewFinalizeRequest(BaseModel):
    selections: list[ReviewFinalChoice] = Field(min_length=1, max_length=120)
    edit_reason: EditReason = "style_preference"
    session_only: bool = False


class ReviewFinalCard(ReviewFinalChoice, ReviewCard):
    start: float
    end: float
    asr_text: str
    discourse_tag: DiscourseTag


class ReviewFinalized(BaseModel):
    final_selection: list[ReviewFinalCard]
    feedback: FeedbackDiffResult
    edit_reason: EditReason


class ReviewSessionResult(ReviewSessionSummary):
    final_selection: list[ReviewFinalCard] = Field(default_factory=list)
    feedback: FeedbackDiffResult | None = None
    edit_reason: EditReason | None = None


class ReviewSessionDetail(ReviewSessionResult):
    segments: list[ReviewSegment]


_segments_adapter = TypeAdapter(list[ReviewSegment])


def _load_session(row: sqlite3.Row) -> ReviewSessionDetail:
    segments = _segments_adapter.validate_json(row["segments_json"])
    final_json = row["final_selection_json"]
    final = ReviewFinalized.model_validate_json(final_json) if final_json is not None else None
    fields = final.model_dump() if final is not None else {}
    return ReviewSessionDetail(
        session_id=row["session_id"],
        title=row["title"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        segment_count=len(segments),
        selected_count=sum(segment.selected_card_uid is not None for segment in segments),
        segments=segments,
        **fields,
    )


class ReviewSessionService:
    def __init__(
        self,
        store: PerihelionStore,
        router: HybridRouter,
        learner: FeedbackLearner,
        media_root: Path,
    ) -> None:
        self.store = store
        self.router = router
        self.learner = learner
        self.media_root = media_root

    def create(self, req: ReviewCreateRequest) -> ReviewSessionCreated:
        segments: list[ReviewSegment] = []
        retrieve = partial(self.router.route, explore=False) if req.rerank else self.router.retrieve_stage1
        used: list[str] = []
        ordered = sorted(req.segments, key=lambda segment: segment.segment_index)
        draft_specs = {}
        for uid in dict.fromkeys(segment.draft_card_uid for segment in ordered):
            if uid is not None:
                card = self.store.get_card(uid)
                if card is None:
                    raise ReviewInputError(f"Grokbot 初选卡不存在：{uid}")
                draft_specs[uid] = card

        for segment in ordered:
            query = RouteQuery(
                asr_text=segment.asr_text,
                discourse_hint=segment.discourse_hint,
                discourse_tag=segment.discourse_tag,
                duration_sec=segment.end - segment.start,
                used_card_ids=used,
                top_k=10,
                final_top_k=5,
            )
            hits = retrieve(query)
            relaxed = not hits
            if relaxed:
                hits = retrieve(query.model_copy(update={"duration_sec": None}))
            if not hits and segment.draft_card_uid is None:
                raise ReviewInputError(f"段落 {segment.segment_index} 无可用候选，请先导入动效卡")
            candidates = [
                ReviewCandidate(
                    **hit.model_dump(), **resolve_card_media(self.media_root, hit.card).model_dump()
                )
                for hit in hits
            ]
            draft_uid = segment.draft_card_uid or candidates[0].card.card_uid
            pinned = None
            if draft_uid not in {hit.card.card_uid for hit in candidates}:
                spec = draft_specs[draft_uid]
                pinned = ReviewCard(
                    card=spec, **resolve_card_media(self.media_root, spec).model_dump()
                )
            segments.append(ReviewSegment(
                **segment.model_dump(exclude={"draft_card_uid"}),
                draft_card_uid=draft_uid,
                draft_origin="grokbot" if segment.draft_card_uid else "top1",
                draft_card=pinned,
                candidates=candidates,
                duration_filter_relaxed=relaxed,
            ))
            used.append(draft_uid)

        session_id = uuid4().hex
        self.store.create_review_session(
            session_id, req.title, _segments_adapter.dump_json(segments).decode()
        )
        return ReviewSessionCreated(session_id=session_id)

    def list(self, *, limit: int, offset: int) -> list[ReviewSessionSummary]:
        return [
            ReviewSessionSummary.model_validate(dict(row))
            for row in self.store.list_review_sessions(limit=limit, offset=offset)
        ]

    def get(
        self, session_id: str, *, connection: sqlite3.Connection | None = None
    ) -> ReviewSessionDetail:
        row = self.store.get_review_session(session_id, connection=connection)
        if row is None:
            raise ReviewNotFound("未找到选卡会话")
        return _load_session(row)

    def select(self, session_id: str, req: ReviewDraftSelection) -> ReviewDraftSelection:
        with self.store.transaction() as conn:
            session = self.get(session_id, connection=conn)
            if session.status == "finalized":
                raise ReviewConflict("这期会话已定稿")
            segment = next(
                (segment for segment in session.segments if segment.segment_index == req.segment_index),
                None,
            )
            if segment is None:
                raise ReviewInputError(f"未找到段落 {req.segment_index}")
            if req.selected_card_uid is not None:
                segment.find_card(req.selected_card_uid)
            segment.selected_card_uid = req.selected_card_uid
            self.store.update_review_session(
                conn, session_id, _segments_adapter.dump_json(session.segments).decode()
            )
        return req

    @staticmethod
    def _check_replay(
        session: ReviewSessionDetail, req: ReviewFinalizeRequest, chosen: dict[int, str]
    ) -> ReviewSessionDetail:
        final = {selection.segment_index: selection.final_card_uid
                 for selection in session.final_selection}
        if (
            chosen == final
            and {choice.segment_index: choice.adaptation_note for choice in req.selections}
            == {selection.segment_index: selection.adaptation_note
                for selection in session.final_selection}
            and req.edit_reason == session.edit_reason
            and session.feedback is not None
            and req.session_only == session.feedback.session_only
        ):
            return session
        raise ReviewConflict("这期会话已用不同选卡或反馈设置定稿")

    def finalize(self, session_id: str, req: ReviewFinalizeRequest) -> ReviewSessionDetail:
        session = self.get(session_id)
        chosen = {choice.segment_index: choice.final_card_uid for choice in req.selections}
        if len(chosen) != len(req.selections):
            raise ReviewInputError("每个段落只接受一个定稿选项")
        if session.status == "finalized":
            return self._check_replay(session, req, chosen)
        if chosen.keys() != {segment.segment_index for segment in session.segments}:
            raise ReviewInputError("定稿请求须包含本会话的全部段落")
        choices_by_segment = {choice.segment_index: choice for choice in req.selections}

        draft: list[PlannedCard] = []
        final: list[PlannedCard] = []
        subtitles: list[AsrSegment] = []
        selection: list[ReviewFinalCard] = []
        for segment in session.segments:
            uid = chosen[segment.segment_index]
            selected = segment.find_card(uid)
            timing = {
                "start": segment.start, "end": segment.end, "discourse_tag": segment.discourse_tag,
            }
            draft.append(PlannedCard(card_uid=segment.draft_card_uid or "", **timing))
            final.append(PlannedCard(card_uid=uid, **timing))
            subtitles.append(AsrSegment(start=segment.start, end=segment.end, text=segment.asr_text))
            selection.append(ReviewFinalCard(
                segment_index=segment.segment_index, final_card_uid=uid,
                adaptation_note=choices_by_segment[segment.segment_index].adaptation_note,
                asr_text=segment.asr_text, **timing, **selected.model_dump(),
            ))

        diff = FeedbackDiffRequest(
            event_id=f"review_session_{session_id}", draft_cards=draft, final_cards=final,
            asr_segments=subtitles, edit_reason=req.edit_reason, session_only=req.session_only,
        )
        prepared = self.learner.prepare_diff(diff)
        with self.store.transaction() as conn:
            current = self.get(session_id, connection=conn)
            if current.status == "finalized":
                return self._check_replay(current, req, chosen)
            feedback = self.learner.process_diff(diff, prepared=prepared, connection=conn)
            for segment in current.segments:
                segment.selected_card_uid = chosen[segment.segment_index]
            self.store.update_review_session(
                conn,
                session_id,
                _segments_adapter.dump_json(current.segments).decode(),
                final_selection_json=ReviewFinalized(
                    final_selection=selection, feedback=feedback, edit_reason=req.edit_reason
                ).model_dump_json(),
            )
            return self.get(session_id, connection=conn)
