"""M7 wire types. Optional values are still required on the wire."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

ID = Annotated[str, Field(pattern=r"\S")]
Nat = Annotated[int, Field(ge=0)]
Pos = Annotated[int, Field(gt=0)]
SHA = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Mode = Literal["mock", "live"]
Status = Literal[
    "planning",
    "rendering",
    "checking",
    "repairing",
    "awaiting_review",
    "blocked",
    "preview_ready",
    "accepted",
    "exported",
    "cancelled",
]
Op = Literal[
    "preflight",
    "preview",
    "export",
    "edit",
    "restore",
    "confirm_asset",
    "select_preview",
    "approve",
    "feedback",
    "resume",
    "cancel",
]


class Model(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always"
    )


class Ref(Model):
    artifact_id: ID
    sha256: SHA
    kind: ID


class VersionedRef(Model):
    revision: Nat
    ref: Ref


class Identity(Model):
    project_id: ID
    group_id: ID
    segment_ids: list[ID] = Field(min_length=1)
    source_revision: Nat
    intent_run_id: Nat
    revision: Nat
    plan_ref: Ref
    execution: Mode

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.plan_ref.kind != "plan" or len(set(self.segment_ids)) != len(self.segment_ids):
            raise ValueError("invalid plan kind or duplicate segments")
        return self


class RunCreate(Identity):
    schema_version: Literal["run_create.v1"]
    command_id: ID


class Usage(Model):
    elapsed_ms: Nat
    tokens: Nat | None
    cost_usd: Annotated[float, Field(ge=0)] | None


class Budget(Usage):
    repairs_used: Nat
    transport_retries_used: Nat


class AgentState(Identity):
    schema_version: Literal["agent_state.v1"]
    run_id: ID
    state_version: Pos
    status: Status
    step_id: ID | None
    attempt_id: ID | None
    wait_reason: ID | None
    next_actions: list[Op]
    last_seq: Nat
    budget: Budget
    latest_success: VersionedRef | None
    selected: VersionedRef | None
    approved: VersionedRef | None
    exported: VersionedRef | None

    @model_validator(mode="after")
    def invariants(self) -> Self:
        if self.execution == "mock" and (self.selected or self.approved or self.exported):
            raise ValueError("simulated run cannot select, approve or export")
        for item in [self.selected, self.approved, self.exported]:
            if item and item.revision != self.revision:
                raise ValueError("obsolete reference")
        if self.approved and not self.selected or self.status == "accepted" and not self.approved:
            raise ValueError("missing selection or approval")
        if (
            bool(self.exported) != (self.status == "exported")
            or self.exported
            and not self.approved
        ):
            raise ValueError("invalid export")
        if self.status in {"cancelled", "exported"} and self.next_actions:
            raise ValueError("terminal runs cannot resume")
        if self.attempt_id and not self.step_id:
            raise ValueError("attempt requires step")
        if (self.status in {"blocked", "awaiting_review"}) != bool(self.wait_reason):
            raise ValueError("inconsistent pause")
        return self


class Size(Model):
    width: Pos
    height: Pos
    fps: Pos


class Edit(Model):
    instruction: ID
    action_ids: list[ID]


class Restore(Model):
    revision: Nat


class Candidate(Model):
    asset_id: ID
    sha256: SHA
    candidate_set_id: ID


class Select(Model):
    artifact_id: ID


class Approve(Select):
    plan_sha256: SHA


class Feedback(Select, Restore):
    schema_version: Literal["human_feedback.v1"]
    feedback_id: ID
    action_ids: list[ID]
    decision: Literal["edit", "accept", "reject"]
    instruction: str
    reason: str
    scope: Literal["action", "group", "project"]


PAYLOAD = {
    "preflight": Size,
    "preview": Size,
    "export": Size,
    "edit": Edit,
    "restore": Restore,
    "confirm_asset": Candidate,
    "select_preview": Select,
    "approve": Approve,
    "feedback": Feedback,
    "resume": Model,
    "cancel": Model,
}


class RunCommand(Model):
    schema_version: Literal["run_command.v1"]
    command_id: ID
    expected_state_version: Nat
    expected_revision: Nat
    op: Op
    payload: dict

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        PAYLOAD[self.op].model_validate(self.payload)
        return self


class RunEvent(Model):
    schema_version: Literal["run_event.v1"]
    event_id: ID
    run_id: ID
    seq: Pos
    project_id: ID
    group_id: ID
    revision: Nat
    step_id: ID | None
    attempt_id: ID | None
    execution: Mode
    actor: Literal["user", "system", "agent", "tool"]
    type: ID
    at: str
    payload: dict


class ToolCall(Model):
    schema_version: Literal["tool_call.v1"]
    run_id: ID
    step_id: ID
    attempt_id: ID
    idempotency_key: ID
    tool: ID
    revision: Nat
    timeout_ms: Pos
    input: dict


class Error(Model):
    code: ID
    message: str
    retryable: bool


class ToolResult(Model):
    schema_version: Literal["tool_result.v1"]
    run_id: ID
    step_id: ID
    attempt_id: ID
    status: Literal["ok", "blocked", "failed", "unknown"]
    output: dict
    error: Error | None
    usage: Usage


class MemoryRecord(Model):
    schema_version: Literal["memory_record.v1"]
    memory_id: ID
    scope: Literal["project", "global"]
    project_id: ID | None
    status: Literal["candidate", "confirmed", "revoked"]
    condition: ID
    suggestion: ID
    exceptions: list[str]
    evidence_event_ids: list[ID]
    version: Nat
