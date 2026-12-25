"""V4 wire types. Always serialize by alias."""

from graphlib import TopologicalSorter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MemoryTopic = Literal[
    "image", "video", "font", "copy", "chart", "diagram", "annotation",
    "background", "layout", "motion", "timing", "style",
]
ActionTarget = Literal["entry", "focus", "layout", "motion", "timing", "transition", "color"]
Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}$")]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    def wire(self):
        return self.model_dump(mode="json", by_alias=True)


class Command(Wire):
    kind: Literal["command.v1"] = Field(alias="schema")
    command_id: Id
    project_id: Id
    workflow_id: Id
    expected_version: int = Field(ge=0)
    op: Literal[
        "start",
        "submit_plan",
        "approve_plan",
        "pause",
        "resume",
        "cancel",
        "retry",
        "abandon_attempt",
        "repair_once",
        "repair_policy",
        "parallelize",
        "lock",
        "unlock",
        "edit",
        "undo",
        "submit_cut",
        "approve_cut",
        "export",
    ]
    target_revision_id: Id
    payload: dict = Field(default_factory=dict)


class Event(Wire):
    kind: Literal["event.v1"] = Field(alias="schema")
    event_id: Id
    seq: int
    at: str
    project_id: Id
    workflow_id: Id
    job_id: Id
    run_id: Id
    type: Id
    actor: Id
    revision_id: Id
    parent_revision_id: Id | None
    payload: dict


class VisualPlan(Wire):
    kind: Literal["visual_plan.v1"] = Field(alias="schema")
    revision_id: Id
    style: dict
    scenes: list[dict] = Field(min_length=1)
    narrative_goal: str
    continuity_rules: list[str]
    query_ids: list[Id]
    decisions: list[dict]


class Shot(Wire):
    shot_id: Id
    segment_ids: list[Id] = Field(min_length=1)
    start_ms: int = Field(ge=0)
    end_ms: int
    actions: list[dict]
    memory_topics: list[MemoryTopic] = Field(default_factory=list, max_length=12)
    action_targets: list[ActionTarget] = Field(default_factory=list, max_length=7)
    anchors: list[dict]
    card_refs: list[dict]
    curated_card_ids: list[Id] = Field(default_factory=list)
    material_slots: list[Id]
    entry_state: dict
    exit_state: dict

    @model_validator(mode="after")
    def bounds(self):
        if self.start_ms >= self.end_ms:
            raise ValueError("empty shot")
        for ref in self.card_refs:
            if not ref.get("card_uid") or any(
                type(i) != int or i < 0 for i in ref.get("action_indices", [])
            ):
                raise ValueError("invalid card")
            if "source_start_ms" in ref or "source_end_ms" in ref:
                start, end = ref.get("source_start_ms"), ref.get("source_end_ms")
                if type(start) is not int or type(end) is not int or not 0 <= start < end:
                    raise ValueError("invalid source interval")
        return self


class Group(Wire):
    group_id: Id
    shot_ids: list[Id] = Field(min_length=1)
    depends_on: list[Id]


class Storyboard(Wire):
    kind: Literal["storyboard.v1"] = Field(alias="schema")
    plan_revision_id: Id
    shots: list[Shot] = Field(min_length=1)
    groups: list[Group] = Field(min_length=1)

    @model_validator(mode="after")
    def graph(self):
        graph = {g.group_id: g.depends_on for g in self.groups}
        ids = [s.shot_id for s in self.shots]
        if len(graph) != len(self.groups) or set(TopologicalSorter(graph).static_order()) != set(
            graph
        ):
            raise ValueError("unknown dependency or duplicate group")
        if len(set(ids)) != len(ids) or sorted(ids) != sorted(
            i for g in self.groups for i in g.shot_ids
        ):
            raise ValueError("each shot needs exactly one writer")
        return self


class ProductionTask(Wire):
    kind: Literal["production_task.v1"] = Field(alias="schema")
    group_id: Id
    attempt_id: Id
    plan_revision_id: Id
    input_digest: Id
    adjacent_state: dict
    preferences: list[dict]
    asset_ids: list[Id]
    output_dir: Id
    render_params: dict
    inputs: dict


class ProductionResult(Wire):
    kind: Literal["production_result.v1"] = Field(alias="schema")
    attempt_id: Id
    input_digest: Id
    status: Literal["completed", "failed", "blocked"]
    source_artifact_id: Id | None = None
    preview_artifact_id: Id | None = None
    keyframes: list[Id] = Field(default_factory=list)
    checks: dict[str, bool] = Field(default_factory=dict)
    reason: Id | None = None

    @model_validator(mode="after")
    def evidence(self):
        if self.status == "completed":
            if not (
                self.source_artifact_id
                and self.preview_artifact_id
                and self.keyframes
                and self.checks
                and all(self.checks.values())
            ):
                raise ValueError("missing production evidence")
        elif not self.reason:
            raise ValueError("missing failure reason")
        return self


class Cut(Wire):
    kind: Literal["cut.v1"] = Field(alias="schema")
    revision_id: Id
    manifest_revision: Id
    group_versions: list[Id] = Field(min_length=1)
    audio_id: Id | None
    subtitle_id: Id | None
    duration_ms: int = Field(gt=0)
    preview_artifact_id: Id
    checks: dict[str, bool]
    export_digest: str = Field(pattern="^[a-f0-9]{64}$")
