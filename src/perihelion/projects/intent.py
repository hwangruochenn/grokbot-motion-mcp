"""M2 contracts, subtitle grounding and Router query projection."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from perihelion.router import RouteQuery
from perihelion.schemas import AsrSegment, DiscourseTag

from .alignment import StrictModel, Subtitle

Purpose = Literal[
    "hook",
    "problem",
    "introduce",
    "explain",
    "demonstrate",
    "compare",
    "evaluate",
    "recommend",
    "summarize",
    "transition",
    "call_to_action",
    "other",
]
RelationType = Literal[
    "parallel",
    "composition",
    "hierarchy",
    "sequence",
    "comparison",
    "selection",
    "ranking",
    "integration",
    "decomposition",
    "mapping",
    "many_to_one",
    "one_to_many",
    "cause_effect",
    "condition",
    "exception",
    "replacement",
    "other",
]
BeatType = Literal[
    "introduce",
    "enumerate",
    "expand",
    "compare",
    "turn",
    "filter",
    "focus",
    "switch_focus",
    "accumulate",
    "split",
    "reveal",
    "consolidate",
    "summarize",
    "return_overview",
    "other",
]


class Boundary(StrictModel):
    end_id: str
    reason: str


class Evidence(StrictModel):
    subtitle_id: str
    quote: str


class Entity(StrictModel):
    id: str
    name: str
    evidence: Evidence


class Group(StrictModel):
    id: str
    members: list[str]
    declared_count: int | None
    evidence: Evidence


class GlobalContext(StrictModel):
    topic: str
    summary: str
    entities: list[Entity]
    groups: list[Group]


class Segmentation(StrictModel):
    boundaries: list[Boundary]
    global_context: GlobalContext | None = None


class Relation(StrictModel):
    id: str = ""
    type: RelationType
    sources: list[str]
    targets: list[str]
    description: str
    evidence: list[Evidence]


class SemanticBeat(StrictModel):
    id: str
    description: str = ""
    relation_ids: list[str] = Field(default_factory=list)
    type: BeatType
    targets: list[str]
    before_count: int | None
    after_count: int | None
    evidence: Evidence


class Outcome(StrictModel):
    type: Literal[
        "overview",
        "focused_entity",
        "selected_subset",
        "consolidated",
        "ranked",
        "conclusion",
        "unresolved",
        "open",
    ]
    targets: list[str]
    count: int | None
    evidence: Evidence


class Focus(StrictModel):
    entity_id: str
    evidence: Evidence


class VisualRequirement(StrictModel):
    beat_id: str
    text: str


class IntentFrame(StrictModel):
    purpose: list[Purpose]
    discourse_tag: DiscourseTag
    entities: list[Entity]
    groups: list[Group]
    relations: list[Relation]
    progression: list[SemanticBeat]
    outcome: Outcome | None
    next_focus: Focus | None
    ambiguities: list[str]
    visual_requirements: list[VisualRequirement]
    semantic_hint: str = ""
    structure_hint: str = ""


class BeatHint(StrictModel):
    beat_ids: list[str]
    hint: str


class RetrievalHints(StrictModel):
    semantic_hint: str
    structure_hint: str
    beat_hints: list[BeatHint]

    def validate_for(self, frame: IntentFrame) -> None:
        if not self.semantic_hint.strip() or not self.structure_hint.strip():
            raise ValueError("empty semantic or structure hint")
        ids = [beat.id for beat in frame.progression]
        seen = set()
        for item in self.beat_hints:
            if not item.hint.strip() or not item.beat_ids or item.beat_ids[0] not in ids:
                raise ValueError(f"empty hint or unknown beat: {item.beat_ids}")
            start = ids.index(item.beat_ids[0])
            if ids[start : start + len(item.beat_ids)] != item.beat_ids:
                raise ValueError(f"expected consecutive beat IDs in order: {item.beat_ids}")
            key = tuple(item.beat_ids)
            if key in seen:
                raise ValueError(f"duplicate beat interval: {key}")
            seen.add(key)


class IntentSegment(StrictModel):
    retrieval_hints: RetrievalHints | None = None
    retrieval_source: Literal["legacy", "model", "frame", "asr"] = "legacy"
    subtitles: list[Subtitle]
    boundary_reason: str
    frame: IntentFrame | None = None
    degraded: bool = False
    route_query: RouteQuery


class IntentAttempt(StrictModel):
    input_refs: dict[str, list[str]] = Field(default_factory=dict)
    prompt_digest: str = ""
    stage: Literal["segment", "extract", "rewrite"]
    segment_number: int | None
    raw: str | None = None
    error: str | None = None
    usage: dict[str, int] = Field(default_factory=dict)
    elapsed_ms: int = 0


class IntentRun(StrictModel):
    global_context: GlobalContext | None = None
    project_id: str
    source_revision: int
    audio_sha256: str
    model: str
    prompt_version: str
    segmentation_degraded: bool
    segments: list[IntentSegment]
    attempts: list[IntentAttempt]
    parent_run_id: int | None = None
    reviewed_segment: int | None = None


def validate_boundaries(plan: Segmentation, subtitles: list[Subtitle]) -> None:
    positions = {subtitle.id: index for index, subtitle in enumerate(subtitles)}
    previous = -1
    for boundary in plan.boundaries:
        position = positions.get(boundary.end_id)
        if position is None or position <= previous:
            raise ValueError(f"unknown, repeated or out-of-order boundary: {boundary.end_id}")
        if not boundary.reason.strip():
            raise ValueError(f"empty boundary reason: {boundary.end_id}")
        previous = position
    if previous != len(subtitles) - 1:
        raise ValueError(f"final boundary must be {subtitles[-1].id}")
    info = plan.global_context
    if info:
        if not info.topic.strip() or not info.summary.strip():
            raise ValueError("topic and summary must be nonempty")
        texts = {line.id: line.text for line in subtitles}
        validate_objects(info, texts, texts)


def check_evidence(evidence: Evidence, allowed: dict[str, str]) -> None:
    if not evidence.quote.strip() or evidence.quote not in allowed.get(evidence.subtitle_id, ""):
        raise ValueError(f"quote does not match a permitted subtitle: {evidence.subtitle_id}")


def validate_objects(
    frame: GlobalContext | IntentFrame,
    context: dict[str, str],
    local: dict[str, str],
    info: GlobalContext | None = None,
) -> tuple[set[str], set[str]]:
    known = {obj.id: obj for obj in [*info.entities, *info.groups]} if info else {}
    objects = [*frame.entities, *frame.groups]
    if len({obj.id for obj in objects}) != len(objects):
        raise ValueError("duplicate entity or group ID")
    for obj in objects:
        if not obj.id.strip():
            raise ValueError("empty object ID")
        original = known.get(obj.id)
        if original and obj != original:
            raise ValueError(f"global ID must retain its original definition: {obj.id}")
        if not original:
            check_evidence(obj.evidence, local if isinstance(obj, Group) else context)
        known[obj.id] = obj
    entities = {key for key, obj in known.items() if isinstance(obj, Entity)}
    for entity in frame.entities:
        if not entity.name.strip() or entity.name not in entity.evidence.quote:
            raise ValueError(f"entity name must appear in its evidence: {entity.id}")
    for group in frame.groups:
        if not set(group.members) <= entities or len(set(group.members)) != len(group.members):
            raise ValueError(f"invalid group members: {group.id}")
        if group.declared_count is not None and group.declared_count < len(group.members):
            raise ValueError(f"declared count smaller than known members: {group.id}")
    return entities, set(known)


def validate_frame(
    frame: IntentFrame,
    current: list[Subtitle],
    before: list[Subtitle],
    after: list[Subtitle],
    info: GlobalContext | None = None,
    *,
    legacy: bool = False,
) -> None:
    local = {line.id: line.text for line in current}
    context = {line.id: line.text for line in [*before, *current, *after]}
    entities, targets = validate_objects(frame, context, local, info)
    beats = {beat.id for beat in frame.progression}
    if not beats or len(beats) != len(frame.progression):
        raise ValueError("missing progression or duplicate beat ID")
    if any(not key.strip() for key in targets | beats):
        raise ValueError("entity, group and beat IDs must be nonempty")

    if not legacy:
        if any(
            not r.id.strip() or r.type in {"many_to_one", "one_to_many"} for r in frame.relations
        ):
            raise ValueError("provide relation IDs and semantic relation types")
        if any(not beat.description.strip() for beat in frame.progression):
            raise ValueError("each beat needs a description")
        if frame.next_focus and frame.next_focus.evidence.subtitle_id not in {s.id for s in after}:
            raise ValueError("next_focus must cite the following segment")
    relation_ids = set()
    for relation in frame.relations:
        if relation.id in relation_ids or not relation.description.strip():
            raise ValueError("duplicate relation ID or missing description")
        if relation.id.strip():
            relation_ids.add(relation.id)
        if not legacy and not (relation.sources or relation.targets):
            raise ValueError(f"empty relation: {relation.id}")
        if not set(relation.sources + relation.targets) <= targets or not relation.evidence:
            raise ValueError(f"invalid references or missing evidence: {relation.type}")
        for evidence in relation.evidence:
            check_evidence(evidence, context)
        if not any(evidence.subtitle_id in local for evidence in relation.evidence):
            raise ValueError(f"relation lacks evidence from the current segment: {relation.type}")
    positions = {line.id: index for index, line in enumerate(current)}
    previous = -1
    for beat in frame.progression:
        if not set(beat.relation_ids) <= relation_ids:
            raise ValueError(f"unknown relation referenced by beat: {beat.id}")
        check_evidence(beat.evidence, local)
        position = positions[beat.evidence.subtitle_id]
        if position < previous or not set(beat.targets) <= targets:
            raise ValueError(f"out-of-order beat or invalid target: {beat.id}")
        for count in (beat.before_count, beat.after_count):
            if count is not None and count < 0:
                raise ValueError(f"negative beat count: {beat.id}")
        if (
            beat.type == "filter"
            and beat.before_count is not None
            and beat.after_count is not None
            and beat.after_count > beat.before_count
        ):
            raise ValueError(f"filter increases the number of objects: {beat.id}")
        previous = position
    if frame.outcome:
        check_evidence(frame.outcome.evidence, local)
        if not set(frame.outcome.targets) <= targets:
            raise ValueError("invalid outcome target")
        if frame.outcome.count is not None and frame.outcome.count < 0:
            raise ValueError("negative outcome count")
    if frame.next_focus:
        check_evidence(
            frame.next_focus.evidence, {**local, **{line.id: line.text for line in after}}
        )
        if frame.next_focus.entity_id not in entities:
            raise ValueError("next_focus must refer to a known entity")
    for requirement in frame.visual_requirements:
        if requirement.beat_id not in beats or not requirement.text.strip():
            raise ValueError("visual requirement needs an existing beat and nonempty text")


def build_query(subtitles: list[Subtitle], frame: IntentFrame | None) -> RouteQuery:
    return RouteQuery(
        asr_segments=[
            AsrSegment(start=line.start_ms / 1000, end=line.end_ms / 1000, text=line.text)
            for line in subtitles
        ],
        asr_text=" ".join(line.text for line in subtitles),
        discourse_hint=frame.semantic_hint if frame else "",
        discourse_tag=frame.discourse_tag if frame else "general",
        duration_sec=(subtitles[-1].end_ms - subtitles[0].start_ms) / 1000,
    )
