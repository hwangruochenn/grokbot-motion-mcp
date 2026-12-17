"""Prepare a reproducible candidate pool from independent M3 rankings."""

from __future__ import annotations

from collections import defaultdict
from itertools import zip_longest
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from perihelion.card_retrieval import CardRetriever, RetrievalResults
from perihelion.projects.intent import IntentFrame, IntentSegment, RetrievalHints


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    utterance: str = Field(min_length=1)
    retrieval_hints: RetrievalHints
    duration_sec: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    frame: IntentFrame | None = None
    exclude_card_prefixes: list[str] = Field(default_factory=list)
    max_materials: int | None = Field(default=None, ge=0)
    constraints: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_hints(self) -> Self:
        if self.frame:
            self.retrieval_hints.validate_for(self.frame)
        for beat in self.retrieval_hints.beat_hints:
            if not beat.beat_ids or not beat.hint.strip():
                raise ValueError("missing beat IDs or query")
        return self

    @classmethod
    def from_segment(cls, segment: IntentSegment) -> Self:
        if not segment.retrieval_hints:
            raise ValueError("M4 requires M2.4 retrieval_hints")
        route = segment.route_query
        return cls(
            utterance=route.resolved_utterance_text() or "".join(s.text for s in segment.subtitles),
            retrieval_hints=segment.retrieval_hints,
            frame=segment.frame,
            duration_sec=route.resolved_duration_sec(),
            max_materials=route.max_materials,
            exclude_card_prefixes=route.exclude_card_prefixes,
        )


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    top_k: int = Field(default=20, ge=1)
    beat_top_k: int = Field(default=10, ge=1)
    pool_size: int = Field(default=10, ge=1, le=100)
    partial_slots: int = Field(default=3, ge=0)
    rrf_k: float = Field(default=60, ge=0)
    semantic_weight: float = Field(default=1, gt=0)
    structure_weight: float = Field(default=1, gt=0)


class Candidate(BaseModel):
    id: str = ""
    card_uid: str
    content_hash: str
    mode: Literal["full", "partial"]
    source_start_sec: float
    source_end_sec: float
    action_indices: list[int]
    beat_id: str | None = None
    query_beat_ids: list[list[str]] = Field(default_factory=list)
    ranks: dict[str, int]
    rrf: float | None = None
    duration_factor: float
    document: dict


class Snapshot(BaseModel):
    query: Query
    options: Options
    profile_version: str
    rankings: RetrievalResults
    candidates: list[Candidate]
    excluded: dict[str, str]


def _interleave(groups):
    for row in zip_longest(*groups):
        yield from (item for item in row if item is not None)


def prepare(query: Query, retriever: CardRetriever, options: Options | None = None) -> Snapshot:
    cfg = options or Options()
    hits = retriever.search_hints(query.retrieval_hints, top_k=cfg.top_k, beat_top_k=cfg.beat_top_k)
    excluded = {}
    cards = {}

    def source(hit):
        uid = hit.card_uid
        if uid.startswith(tuple(p for p in query.exclude_card_prefixes if p)):
            excluded[uid] = "excluded_source"
            return None
        key = (uid, hit.content_hash)
        if key not in cards:
            cards[key] = retriever.get_card(*key)
        return cards[key]

    full = {}
    for channel, ranking, weight in (
        ("semantic", hits.semantic, cfg.semantic_weight),
        ("structure", hits.structure, cfg.structure_weight),
    ):
        for rank, hit in enumerate(ranking, 1):
            card = source(hit)
            if card is None:
                continue
            uid = hit.card_uid
            if query.max_materials is not None and len(card.materials) > query.max_materials:
                excluded[uid + ":full"] = "material_limit"
                continue
            if uid not in full:
                factor = 1.0
                if query.duration_sec:
                    ratio = card.duration / query.duration_sec
                    factor = min(1.0, 2 / ratio, 2 * ratio)
                full[uid] = Candidate(
                    card_uid=uid,
                    content_hash=hit.content_hash,
                    mode="full",
                    source_start_sec=card.start,
                    source_end_sec=card.end,
                    action_indices=list(range(len(card.actions))),
                    ranks={},
                    rrf=0,
                    duration_factor=factor,
                    document={
                        "mode": "full",
                        "duration_sec": card.duration,
                        "materials": card.materials,
                        "actions": [
                            {"index": i, "cue": a.cue, "action": a.action}
                            for i, a in enumerate(card.actions)
                        ],
                    },
                )
            item = full[uid]
            item.ranks[channel] = rank
            item.rrf += weight / (cfg.rrf_k + rank)
            item.document[channel + "_text"] = hit.matched_text

    # Keep different source intervals separate. A beat hit never votes for its parent.
    partial = {}
    groups = defaultdict(list)
    for group_no, group in enumerate(hits.beats):
        for rank, hit in enumerate(group.hits, 1):
            card = source(hit)
            if card is None:
                continue
            indices = hit.action_indices
            if (
                not indices
                or indices[0] < 0
                or indices[-1] >= len(card.actions)
                or indices != sorted(set(indices))
                or not card.start <= hit.source_start_sec < hit.source_end_sec <= card.end
            ):
                raise ValueError("invalid local action interval")
            key = (hit.card_uid, tuple(indices))
            if key not in partial:
                actions = [
                    {"index": i, "cue": card.actions[i].cue, "action": card.actions[i].action}
                    for i in hit.action_indices
                ]
                duration = round(hit.source_end_sec - hit.source_start_sec, 6)
                partial[key] = Candidate(
                    card_uid=hit.card_uid,
                    content_hash=hit.content_hash,
                    mode="partial",
                    source_start_sec=hit.source_start_sec,
                    source_end_sec=hit.source_end_sec,
                    action_indices=hit.action_indices,
                    beat_id=hit.beat_id,
                    ranks={},
                    duration_factor=min(1, 2 * query.duration_sec / duration)
                    if query.duration_sec
                    else 1,
                    document={
                        "mode": "partial",
                        "duration_sec": duration,
                        "beat_text": hit.matched_text,
                        "actions": actions,
                        "materials": None,
                    },
                )
            item = partial[key]
            item.ranks[f"beat_{group_no}"] = rank
            item.query_beat_ids.append(group.query_beat_ids)
            groups[group_no].append(item)

    ordered = sorted(full.values(), key=lambda c: (-c.rrf * c.duration_factor, c.card_uid))
    seen = set()
    fragments = []
    for group in groups.values():
        group.sort(key=lambda c: -c.duration_factor)
    for fragment in _interleave(groups.values()):
        key = (fragment.card_uid, fragment.beat_id)
        if key not in seen:
            seen.add(key)
            fragment.document["query_beat_ids"] = fragment.query_beat_ids
            fragments.append(fragment)

    # Reserve space for partial reuse. Vacant slots go to the other pool.
    reserve = min(cfg.partial_slots, len(fragments), cfg.pool_size - int(bool(ordered)))
    n_full = min(len(ordered), cfg.pool_size - reserve)
    candidates = ordered[:n_full]
    if cfg.partial_slots:
        # Let local evidence reach the baseline Top-3 without comparing RRF to cosine.
        for offset, fragment in enumerate(fragments[: cfg.pool_size - n_full]):
            candidates.insert(3 * offset + 2, fragment)
    for i, item in enumerate(candidates, 1):
        item.id = f"C{i:02d}"
    return Snapshot(
        query=query,
        options=cfg,
        profile_version=retriever.profile_version,
        rankings=hits,
        candidates=candidates,
        excluded=excluded,
    )
