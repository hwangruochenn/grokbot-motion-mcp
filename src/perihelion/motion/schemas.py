"""M5 boundary types. The LLM never authors project identity, timecodes or approval."""
from typing import Literal

from pydantic import Field, model_validator

from perihelion.projects.alignment import StrictModel, Subtitle, TimeRange


class State(StrictModel):
    visible: list[str] = Field(default_factory=list)
    focus: str | None = None


class Phase(StrictModel):
    id: str
    line: Subtitle
    quote: str
    goal: str
    # A manual or aligned word time is absolute. Without it the finest clock is a subtitle.
    at_ms: int | None = None
    focus: str | None = None
    overview: bool = False


class Reference(StrictModel):
    uid: str
    content_hash: str
    title: str
    preview: str | None
    materials: list[str]
    actions: list[dict]
    hits: list[dict] = Field(default_factory=list)


class Context(TimeRange):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")
    title: str
    project_id: str
    source_revision: int
    intent_run_id: int
    base_kind: str
    locks: list[str] = Field(default_factory=lambda:["base","caption_zone"])
    safe_rect: list[float] = Field(default_factory=lambda:[0.08,0.09,0.84,0.52])
    entities: dict[str,str]
    phases: list[Phase]
    refs: dict[str,Reference]
    entry_state: State = Field(default_factory=State)
    issues: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_context(self):
        x,y,w,h=self.safe_rect
        if not (0<=x<x+w<=1 and 0<=y<y+h<=1):
            raise ValueError("无效安全区")
        if not self.phases or len({p.id for p in self.phases})!=len(self.phases):
            raise ValueError("阶段为空或 ID 重复")
        for p in self.phases:
            if not self.start_ms<=p.line.start_ms<p.line.end_ms<=self.end_ms or not p.quote or p.quote not in p.line.text:
                raise ValueError(f"{p.id} 字幕证据无效")
            if p.at_ms is not None and not p.line.start_ms<=p.at_ms<p.line.end_ms:
                raise ValueError(f"{p.id} 标记越界")
        if not set(self.entry_state.visible)<=self.entities.keys() or (self.entry_state.focus and self.entry_state.focus not in self.entry_state.visible):
            raise ValueError("入口对象不存在")
        return self


class Borrow(StrictModel):
    ref: str
    indices: list[int]
    keep: str


class Shot(StrictModel):
    phase: str
    picture: str
    reason: str
    sources: list[Borrow]


class Board(StrictModel):
    title: str
    shots: list[Shot]


class Options(StrictModel):
    boards: list[Board]


class Move(StrictModel):
    action_id: str
    phase: str
    op: Literal["stagger_slide","bounce","focus","custom"]
    targets: list[str]
    after: str | None = None
    duration_ms: int = Field(default=500,ge=1,le=120000)
    direction: Literal["left","right"] = "right"
    stagger_ms: int = Field(default=200,ge=0,le=5000)
    amplitude_ratio: float = Field(default=0.06,ge=0,le=0.25)
    scale: float = Field(default=1.25,ge=1,le=2)
    others: Literal["dim","keep"] = "dim"
    detail: str
    sources: list[Borrow] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)

    def params(self):
        fields={"stagger_slide":["direction","stagger_ms"],"bounce":["amplitude_ratio"],
                "focus":["scale","others"],"custom":["detail"]}
        return self.model_dump(include=set(fields[self.op]))


class Creative(StrictModel):
    moves: list[Move]
    explanation: str
    lesson: str = ""


class Timed(TimeRange):
    action_id: str
    op: Literal["stagger_slide","bounce","focus"]
    targets: list[str]
    params: dict


class Render(TimeRange):
    schema_version: Literal["motion.v1"]="motion.v1"
    project_id: str
    source_revision: int
    intent_run_id: int
    group_id: str
    revision: int
    status: Literal["proposed","needs_review","approved"]
    issues: list[str]
    base_kind: str
    locks: list[str]
    safe_rect: list[float]
    entities: dict[str,str]
    entry_state: State
    actions: list[Timed]
    exit_state: State


class Revision(StrictModel):
    context: Context
    revision: int = 0
    boards: list[Board] = Field(default_factory=list)
    picks: list[int] = Field(default_factory=list)
    creative: Creative | None = None
    plan: Render | None = None
    instruction: str = ""
    locked: list[str] = Field(default_factory=list)
    anchors: dict[str,int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    trace: list[dict] = Field(default_factory=list)
    event: str = "open"
    mode: str = "offline"
    restored_from: int | None = None


class Change(StrictModel):
    expected: int = Field(ge=0)
    op: Literal["generate","plan","edit","approve","restore","skip"]
    online: bool = False
    picks: list[int] = Field(default_factory=list)
    instruction: str = Field(default="",max_length=2000)
    locked: list[str] = Field(default_factory=list)
    anchors: dict[str,int] = Field(default_factory=dict)
    restore: int | None = None
