"""Deterministic motion.v1 card renderer. Times are absolute until quantization."""

import math
from functools import lru_cache
from typing import Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Slide(Strict):
    direction: Literal["left", "right"]
    stagger_ms: int = Field(ge=0)


class Bounce(Strict):
    amplitude_ratio: float = Field(ge=0, le=0.25)


class Focus(Strict):
    scale: float = Field(ge=1, le=2)
    others: Literal["dim", "keep"]


class Overview(Strict):
    pass


OPS = {"stagger_slide": Slide, "bounce": Bounce, "focus": Focus, "overview": Overview}


class Action(Strict):
    action_id: str = Field(min_length=1)
    op: Literal["stagger_slide", "bounce", "focus", "overview"]
    targets: list[str] = Field(min_length=1)
    start_ms: int
    end_ms: int
    params: dict


class State(Strict):
    visible: list[str]
    focus: str | None


class Plan(Strict):
    schema_version: Literal["motion.v1"]
    project_id: str = Field(min_length=1)
    source_revision: int = Field(ge=0)
    intent_run_id: int = Field(ge=0)
    group_id: str = Field(min_length=1)
    revision: int = Field(ge=0)
    status: Literal["approved"]
    issues: list[str] = Field(max_length=0)
    start_ms: int = Field(ge=0)
    end_ms: int
    base_kind: str
    locks: list[str]
    safe_rect: list[float] = Field(min_length=4, max_length=4)
    entities: dict[str, str]
    entry_state: State
    exit_state: State
    actions: list[Action]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def frame(ms, fps):
    return (ms * fps + 500) // 1000


def font_path(name=None):
    for candidate in [name] if name else ["msyhbd.ttc", "PingFang.ttc", "NotoSansCJK-Bold.ttc"]:
        try:
            return ImageFont.truetype(candidate, 32).path
        except OSError:
            continue
    raise ValueError("Chinese font unavailable, specify --font")


def coverage(path, text):
    font = ImageFont.truetype(path, 36)
    missing = bytes(font.getmask(chr(0x10FFFF)))
    for c in sorted(set(text)):
        if c != " ":
            mask = bytes(font.getmask(c))
            require(c.isprintable() and any(mask) and mask != missing, f"missing glyph {c!r}")


def pulse(t):
    # First peak at 1/4, second peak only 30%, zero at both ends.
    return -math.sin(2 * math.pi * t) * (1 if t <= 0.5 else 0.3)


@lru_cache(maxsize=128)
def tile(path, label, number, w, h, size):
    im = Image.new("RGBA", (w, h))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 6, fill="#fcf8ed")
    accent = "#007565"
    f = ImageFont.truetype(path, size)
    small = ImageFont.truetype(path, round(h * 0.16))
    d.text((w * 0.12, h * 0.23), f"{number:02}", font=small, anchor="lm", fill=accent)
    d.line((w * 0.34, h * 0.24, w * 0.88, h * 0.24), fill="#a4cdc2", width=max(1, h // 60))
    d.text((w * 0.5, h * 0.63), label, font=f, anchor="mm", fill="#112939")
    return im


class Scene:
    def __init__(self, plan, size=(1280, 720), fps=60, font=None, style=None):
        self.style = style
        self.p, self.size, self.fps = p, (w, h), rate = plan, size, fps
        require(1 <= rate <= 120 and min(size) >= 64 and not (w % 2 or h % 2), "invalid canvas/fps")
        self.first = frame(p.start_ms, fps)
        self.count = frame(p.end_ms, fps) - self.first
        require(self.count > 0, "empty group")
        require(p.entry_state.focus is None, "focused entry requires previous layout")
        self.ids = list(p.entry_state.visible)
        require(len(set(self.ids)) == len(self.ids), "duplicate entry")
        ready = dict.fromkeys(self.ids, 0)
        busy = {}
        seen = set()
        focus = None
        self.events = []
        for a in sorted(p.actions, key=lambda a: a.start_ms):
            msg = a.action_id
            require(
                msg not in seen and len(set(a.targets)) == len(a.targets), msg + ": duplicate id"
            )
            seen.add(msg)
            require(0 <= a.start_ms < a.end_ms <= p.end_ms - p.start_ms, msg + ": outside group")
            params = OPS[a.op].model_validate(a.params)
            start, end = self.local(a.start_ms), self.local(a.end_ms)
            require(end > start, msg + ": subframe action")
            if isinstance(params, Slide):
                span = a.end_ms - a.start_ms - (len(a.targets) - 1) * params.stagger_ms
                for i, k in enumerate(a.targets):
                    t = a.start_ms + i * params.stagger_ms
                    s, e = self.local(t), self.local(t + span)
                    require(k not in ready and e > s, msg + ": duplicate object or invalid stagger")
                    self.ids.append(k)
                    ready[k] = e
                    self.events.append((s, e, [k], params))
            else:
                require(
                    all(ready.get(k, self.count + 1) <= start for k in a.targets),
                    msg + ": target not landed",
                )
                if isinstance(params, Overview):
                    require(a.targets == self.ids, msg + ": overview requires all cards")
                    focus = None
                    keys = [None]
                elif isinstance(params, Focus):
                    require(len(a.targets) == 1, msg + ": focus requires one target")
                    focus = a.targets[0]
                    keys = [None]
                else:
                    keys = a.targets
                for key in keys:
                    require(busy.get(key, 0) <= start, msg + ": conflicting actions")
                    busy[key] = end
                self.events.append((start, end, a.targets, params))
        require(p.exit_state == State(visible=self.ids, focus=focus), "exit_state mismatch")
        require(
            all(k.strip() and p.entities.get(k, "").strip() for k in self.ids), "missing entity"
        )
        x, y, r, b = p.safe_rect
        require(min(x, y) >= 0 and min(r, b) > 0 and x + r <= 1 and y + b <= 1, "invalid safe_rect")
        self.rect = (
            math.ceil(x * w),
            math.ceil(y * h),
            math.floor((x + r) * w),
            min(math.floor((y + b) * h), int(0.78 * h)),
        )
        left, top, right, bottom = self.rect
        self.step = (right - left) / max(1, len(self.ids))
        self.cw = int(min(self.step * 0.745, w * 0.26))
        self.ch = int(min(self.cw * 0.59, (bottom - top) * 0.61, h * 0.21))
        self.font = font_path(font)
        if self.ids:
            require(self.ch >= 48, "too small, use two rows or fewer cards")
            labels = [p.entities[k] for k in self.ids]
            coverage(self.font, "0123456789" + "".join(labels))
            if style is not None:
                from .styles import arrange

                arrange(self, style)
                return
            self.fs = int(self.ch * 0.29)
            while self.fs >= max(16, int(h * 0.03)):
                f = ImageFont.truetype(self.font, self.fs)
                if all(f.getlength(s) <= self.cw * 0.84 for s in labels):
                    break
                self.fs -= 1
            else:
                raise ValueError("text too long, shorten or reflow")

    def local(self, ms):
        return frame(self.p.start_ms + ms, self.fps) - self.first

    def render_frame(self, index, snapshot=None):
        require(0 <= index < self.count, "frame outside group")
        im = Image.new("RGBA", self.size)
        boxes = {}
        left, top, right, bottom = self.rect
        origin = left if self.style is None else (left + right - self.step * len(self.ids)) / 2
        for i, k in enumerate(self.ids):
            emphasis = 0.0
            alpha = float(k in self.p.entry_state.visible)
            dx = dy = 0
            scale = opacity = 1
            for s, e, targets, params in self.events:
                if index < s:
                    continue
                t = min(1, (index - s) / (e - s))
                smooth = t * t * (3 - 2 * t)
                if isinstance(params, Overview):
                    emphasis *= 1 - smooth
                    scale += (1 - scale) * smooth
                    opacity += (1 - opacity) * smooth
                elif isinstance(params, Focus):
                    target = k in targets
                    emphasis += (int(target) - emphasis) * smooth
                    scale += ((params.scale if target else 1) - scale) * smooth
                    opacity += (
                        (1 if target or params.others == "keep" else 0.38) - opacity
                    ) * smooth
                elif k in targets:
                    if isinstance(params, Slide):
                        alpha = min(1, t * 3)
                        dx = (
                            (0.15 if params.direction == "left" else -0.15) * self.cw * (1 - t) ** 3
                        )
                    elif index < e:
                        dy += self.ch * params.amplitude_ratio * pulse(t)
            if not alpha:
                continue
            w, h = round(self.cw * scale), round(self.ch * scale)
            x = round(origin + self.step * (i + 0.5) + dx - w / 2)
            y = round((top + bottom - h) / 2 + dy)
            require(
                left <= x and x + w <= right and top <= y and y + h <= bottom,
                f"{k} frame {index}: outside safe area or caption zone, reflow",
            )
            require(all(x >= box[2] for box in boxes.values()), f"{k}: overlapping cards, reflow")
            boxes[k] = (x, y, x + w, y + h)
            if snapshot is not None:
                snapshot[k] = {
                    "box": boxes[k], "scale": scale, "opacity": alpha * opacity, "z": i, "emphasis": emphasis
                }
            if self.style is None:
                card = tile(self.font, self.p.entities[k], i + 1, w, h, round(self.fs * scale))
            else:
                from .styles import painted, soften

                card = painted(
                    self.style.model_dump_json(),
                    self.font,
                    self.p.entities[k],
                    i + 1,
                    w,
                    h,
                    round(100 * emphasis),
                )

                if opacity < 1:
                    card = soften(card, 1 - opacity, self.style.dim_blur)
            if alpha * opacity < 1:
                card = card.copy()
                card.putalpha(
                    card.getchannel("A").point(lambda v, a=alpha, o=opacity: round(v * a * o))
                )
            im.alpha_composite(card, (x, y))
        return im, boxes
