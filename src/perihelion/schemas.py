"""Core Pydantic v2 data contracts for Perihelion."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

DiscourseTag = Literal[
    "hook",
    "pain",
    "contrast",
    "selection",
    "composition",
    "steps",
    "demo",
    "summary",
    "general",
]

_MATERIAL_SPLIT_RE = re.compile(r"[；;]+")

# 单个视觉动作
class ActionBeat(BaseModel):
    """Single visual sub-beat anchored to a spoken cue inside a choreography card."""

    model_config = ConfigDict(str_strip_whitespace=True)

    source_sec: float = Field(ge=0.0, description="原视频中的绝对秒数")
    clip_sec: float = Field(ge=0.0, description="卡片内部相对起始秒数")
    cue: str = Field(min_length=1, description="口播触发时机概括")
    action: str = Field(min_length=1, description="画面视觉动作描述")

# 带有起止时间的语音识别字幕
class AsrSegment(BaseModel):
    """Single Whisper ASR transcript segment."""

    model_config = ConfigDict(str_strip_whitespace=True)

    start: float = Field(ge=0.0)
    end: float = Field(ge=0.0)
    text: str = Field(default="")

    @model_validator(mode="after")
    def check_time_order(self) -> AsrSegment:
        if self.end < self.start:
            raise ValueError(f"ASR 片段 end({self.end}) 不能小于 start({self.start})")
        return self

# 动效卡片对应的原始视频信息
class SourceMeta(BaseModel):
    """Source video metadata attached to an extracted card pack."""

    model_config = ConfigDict(str_strip_whitespace=True)

    author: str = Field(min_length=1)
    file: str = Field(min_length=1)
    title: str = Field(default="")

    @computed_field
    @property
    def video_hash(self) -> str:
        """Stable 8-char hash identifying the source video across re-imports."""
        raw = f"{self.author}:{self.title or self.file}".encode()
        return hashlib.sha1(raw).hexdigest()[:8]

# 一张完整的组合动效卡片
class ChoreographyCard(BaseModel):
    """Validated composite motion card contract shared across ingest, router, and verifier."""

    model_config = ConfigDict(str_strip_whitespace=True)

    card_uid: str = Field(default="", description="全局唯一 ID: {author}:{video_hash}:{id}")
    id: str = Field(min_length=1, description="原片局部 ID，如 hook / pain / A / parts")
    start: float = Field(ge=0.0)
    end: float = Field(gt=0.0)
    title: str = Field(min_length=1)
    intent: str = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    materials: list[str] = Field(default_factory=list)
    actions: list[ActionBeat] = Field(min_length=1)
    asr: list[AsrSegment] = Field(default_factory=list)

    poster_at: float | None = Field(default=None, ge=0.0)
    video: str | None = None
    poster: str | None = None
    overlay_match: dict[str, Any] | None = None
    review: dict[str, Any] | None = None

    @field_validator("materials", mode="before")
    @classmethod
    def normalize_materials(cls, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, str):
            return [item.strip() for item in _MATERIAL_SPLIT_RE.split(value) if item.strip()]

        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]

        raise TypeError("materials 必须是分号分隔字符串或字符串列表")

    @field_validator("tags", mode="before")
    @classmethod
    def normalize_tags(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        raise TypeError("tags 必须是字符串列表")

    @computed_field
    @property
    def duration(self) -> float:
        """卡片时长（秒），保留 3 位小数。"""
        return round(self.end - self.start, 3)

    @computed_field
    @property
    def cue_chain(self) -> str:
        """按顺序拼接所有子动作的口播触发时机，用于修辞拓扑检索。"""
        return " -> ".join(beat.cue for beat in self.actions)

    @model_validator(mode="after")
    def check_temporal_invariants(self) -> ChoreographyCard:
        if self.end <= self.start:
            raise ValueError(f"卡片 {self.id} 的 end({self.end}) 必须严格大于 start({self.start})")

        clip_secs = [beat.clip_sec for beat in self.actions]
        if clip_secs != sorted(clip_secs):
            raise ValueError(f"卡片 {self.id} 的 actions[].clip_sec 必须非递减: {clip_secs}")

        if clip_secs[-1] > self.duration + 0.5:
            raise ValueError(
                f"卡片 {self.id} 的最后子节拍 clip_sec({clip_secs[-1]}) 超出卡片时长({self.duration})"
            )
        return self

# 一个视频提取出来的整套卡片
class ExtractedCardPack(BaseModel):
    """Top-level JSON schema produced by the upstream Codex extractor."""

    source: SourceMeta
    annotation: str = ""
    cards: list[ChoreographyCard] = Field(min_length=1)

    def materialize_cards(self) -> list[ChoreographyCard]:
        """Return cards populated with globally unique card_uid."""
        vhash = self.source.video_hash
        return [
            card.model_copy(update={"card_uid": f"{self.source.author}:{vhash}:{card.id}"})
            for card in self.cards
        ]

# Agent在新视频中安排的单个动作
class PlannedBeat(BaseModel):
    """Sub-beat trigger scheduled by Grokbot on a target video's timeline."""

    cue: str = Field(min_length=1)
    trigger_sec: float = Field(ge=0.0)

# Agent在新视频中安排的一张动效卡
class PlannedCard(BaseModel):
    """Single card placement in a draft or final choreography plan."""

    card_uid: str = Field(min_length=1)
    discourse_tag: str = Field(default="general", min_length=1)
    start: float = Field(ge=0.0)
    end: float = Field(gt=0.0)
    materials: list[str] = Field(default_factory=list)
    beats: list[PlannedBeat] = Field(default_factory=list)


class VerificationViolation(BaseModel):
    """Structured error emitted by the deterministic sub-beat verifier."""

    rule: str
    card_index: int = Field(ge=0)
    card_uid: str
    message: str
    suggested_fix: str


class VerificationResult(BaseModel):
    """Deterministic verification outcome for a choreography plan."""

    passed: bool
    violations: list[VerificationViolation] = Field(default_factory=list)
