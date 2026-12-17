"""Closed operation catalog, template compilation and guarded local replanning."""

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from .graph import ExecutionPlan, Task
from .models import ID, PAYLOAD, SHA, Edit, Model, Nat, Size
from .store import uid


class Search(Model):
    asset_ids: list[ID | None]


@dataclass(frozen=True)
class ToolSpec:
    port: str
    pool: str
    schema: type[Model]
    authority: Literal["user", "runtime", "repair"]
    timeout_ms: int = 60000


class Reference(Model):
    card_uid: ID
    version: ID
    clip_sha256: SHA
    in_ms: Nat
    out_ms: Nat
    borrow: list[Literal["motion", "style"]] = Field(min_length=1)
    entry_note: str

    @model_validator(mode="after")
    def check(self):
        if self.in_ms >= self.out_ms or len(set(self.borrow)) != len(self.borrow):
            raise ValueError("invalid reference range or borrow")
        return self


class ComponentRequest(Model):
    schema_version: Literal["component_request.v1"]
    request_id: ID
    project_id: ID
    group_id: ID
    revision: Nat
    references: list[Reference]
    instruction: ID
    slots: dict
    editable: list[ID]
    missing_assets: list[ID]

    @model_validator(mode="after")
    def check(self):
        if set(self.missing_assets) != {k for k, v in self.slots.items() if v is None}:
            raise ValueError("inconsistent missing slots")
        return self


TOOLS = {
    "component": ToolSpec("Component.request", "component", ComponentRequest, "runtime"),
    "preflight": ToolSpec("Renderer.render", "check", Size, "runtime"),
    "preview": ToolSpec("Renderer.render", "render", Size, "runtime", 300000),
    "export": ToolSpec("Renderer.render", "render", Size, "user", 300000),
    "search": ToolSpec("Asset.search", "asset", Search, "runtime"),
    "repair": ToolSpec("Planner.apply", "planner", Edit, "repair"),
    **{
        op: ToolSpec("Planner.apply", "planner", PAYLOAD[op], "user")
        for op in ("edit", "restore", "approve", "confirm_asset")
    },
}


def resolve(op, payload, state):
    if op not in TOOLS:
        raise ValueError("unknown tool")
    spec = TOOLS[op]
    spec.schema.model_validate(payload)
    if op in ("approve", "export") and (state.execution != "live" or not state.selected):
        raise ValueError("selection required")
    if op == "export" and not state.approved:
        raise ValueError("approval required")
    return spec


def compile_template(ops, payload, s, version):
    if len(ops) != 1 and ops != ["preflight", "preview"]:
        raise ValueError("unrecognized template")
    tasks = []
    for i, op in enumerate(ops):
        resolve(op, payload, s)
        tasks.append(Task(task_id=str(i), kind=op, depends_on=[str(i - 1)] if i else []))
    return ExecutionPlan(plan_id=uid(), plan_version=version, revision=s.revision, tasks=tasks)


class LocalTask(Model):
    task_id: ID
    kind: Literal["inspect_component", "inspect_assets", "inspect_timing", "inspect_layout"]
    depends_on: list[ID]


def compile_local(proposal, revision, version=1):
    """Experimental DAG is read-only. No tool arguments, edits or approval from a model."""
    if not 1 <= len(proposal) <= 8:
        raise ValueError("invalid local DAG size")
    tasks = [Task(**LocalTask.model_validate(item).model_dump()) for item in proposal]
    return ExecutionPlan(plan_id=uid(), plan_version=version, revision=revision, tasks=tasks)


def local_patch(plan, diagnostics):
    """Only one unambiguous decorative bounce adjustment is supported automatically."""
    if len(diagnostics) != 1 or plan["status"] != "proposed" or plan["issues"]:
        return None
    d = diagnostics[0]
    if d.get("code") != "LAYOUT_OVERFLOW" or not d.get("local_fix") or d.get("route") != "planner":
        return None
    targets = [
        a for a in plan["actions"] if a["action_id"] == d.get("action_id") and a["op"] == "bounce"
    ]
    if len(targets) != 1 or set(plan["locks"]) - {"base", "caption_zone", "transition_out"}:
        return None
    if targets[0]["params"].get("amplitude_ratio", 0) <= 0:
        return None
    return {"instruction": "回弹减半", "action_ids": [d["action_id"]]}


def verify_patch(before, after, patch):
    from copy import deepcopy

    expected = deepcopy(before)
    expected["revision"] = after["revision"]
    for a in expected["actions"]:
        if a["action_id"] in patch["action_ids"]:
            a["params"]["amplitude_ratio"] *= 0.5
    if expected != after:
        raise ValueError("M5 changed more than the authorized patch")
