"""Convert reviewed script timing into a final subtitle track."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

_TIMECODE = r"(\d{2,}):(\d{2}):(\d{2}),(\d{3})"
_SRT_RANGE = re.compile(rf"^{_TIMECODE}\s+-->\s+{_TIMECODE}$")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TimeRange(StrictModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def check_order(self) -> TimeRange:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be greater than start_ms")
        return self


class ScriptLine(StrictModel):
    id: str
    text: str


class Subtitle(TimeRange):
    id: str
    text: str


class LineTiming(StrictModel):
    line_id: str
    span: TimeRange | None


class Alignment(StrictModel):
    audio_sha256: str
    lines: list[LineTiming]


def read_script(text: str) -> list[ScriptLine]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise ValueError("script must contain at least one nonempty line")
    return [ScriptLine(id=f"L{index:03}", text=line) for index, line in enumerate(lines, 1)]


def _milliseconds(parts: tuple[str, ...]) -> int:
    hours, minutes, seconds, milliseconds = map(int, parts)
    if minutes >= 60 or seconds >= 60:
        raise ValueError("invalid SRT timecode")
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def read_srt(text: str, duration_ms: int) -> list[Subtitle]:
    captions = []
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n")
    for block in re.split(r"\n[ \t]*\n", normalized.strip()):
        if not block:
            continue
        lines = block.splitlines()
        match = _SRT_RANGE.fullmatch(lines[1].strip()) if len(lines) >= 3 else None
        if not lines[0].strip().isdigit() or match is None:
            raise ValueError(f"invalid SRT block {len(captions) + 1}")
        caption = Subtitle(
            id=f"S{len(captions) + 1:03}",
            start_ms=_milliseconds(match.groups()[:4]),
            end_ms=_milliseconds(match.groups()[4:]),
            text="\n".join(lines[2:]).strip(),
        )
        if not caption.text or caption.end_ms > duration_ms:
            raise ValueError(f"{caption.id} has empty text or exceeds the recording")
        captions.append(caption)
    return captions


def align_script(
    script: list[ScriptLine], alignment: Alignment, duration_ms: int
) -> list[Subtitle]:
    if [line.line_id for line in alignment.lines] != [line.id for line in script]:
        raise ValueError("provide every script line once in order, using null for omitted lines")
    captions = []
    previous_end = 0
    for line, timing in zip(script, alignment.lines, strict=True):
        if timing.span is None:
            continue
        if timing.span.start_ms < previous_end or timing.span.end_ms > duration_ms:
            raise ValueError(f"{line.id} overlaps a previous line or exceeds the recording")
        captions.append(Subtitle(id=line.id, text=line.text, **timing.span.model_dump()))
        previous_end = timing.span.end_ms
    if not captions:
        raise ValueError("final alignment must contain at least one spoken line")
    return captions


def _timecode(ms: int) -> str:
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{ms:03}"


def render_srt(captions: list[Subtitle]) -> str:
    return "\n".join(
        f"{index}\n{_timecode(caption.start_ms)} --> {_timecode(caption.end_ms)}\n{caption.text}\n"
        for index, caption in enumerate(captions, 1)
    )
