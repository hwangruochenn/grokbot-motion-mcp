"""Measured card style, intentionally independent of motion.v1 timing and identity."""

from functools import lru_cache
from typing import Annotated, Literal

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont
from pydantic import Field

from . import Strict, require

Color = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]


class Style(Strict):
    schema_version: Literal["style.v1"] = "style.v1"
    family: Literal["numbered-directory"] = "numbered-directory"
    source_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    sample_ms: int = Field(ge=0)
    focus_ms: int | None = Field(default=None, ge=0)
    sample_boxes: list[list[int]]
    fill: Color
    text: Color
    accent: Color
    stroke: Color
    dim_blur: float = Field(default=0.027, ge=0, le=0.06)
    aspect: float = Field(ge=0.45, le=1.3)
    gap: float = Field(ge=0.015, le=0.6)
    radius: float = Field(ge=0, le=0.3)
    inset: float = Field(ge=0.04, le=0.28)
    number_top: float = Field(ge=0.025, le=0.25)
    number_height: float = Field(ge=0.16, le=0.42)
    label_top: float = Field(ge=0.5, le=0.82)
    label_height: float = Field(ge=0.065, le=0.18)


def arrange(scene, style):
    left, top, right, bottom = scene.rect
    n = max(1, len(scene.ids))
    zoom = max([1.0] + [getattr(e[3], "scale", 1) for e in scene.events])
    bounce = max([0.0] + [getattr(e[3], "amplitude_ratio", 0) for e in scene.events])
    # Leave room for the largest animated state, including concurrent bounce.
    gap = max(style.gap, (zoom - 1) / 2 + 0.025, 0.16)
    span = n + (n - 1) * gap + max(0.32, zoom - 1)
    scene.cw = int(
        min(
            (right - left - 4) / span,
            (bottom - top - 4) * style.aspect / max(zoom + 2 * bounce, 1.36),
        )
    )
    scene.ch = round(scene.cw / style.aspect)
    scene.step = scene.cw * (1 + gap)
    require(scene.cw >= 65 and scene.ch >= 92, "card too small, use fewer items or a larger output")
    scene.fs = int(scene.ch * style.label_height)
    for k in scene.ids:
        lines_for(
            scene.font,
            scene.p.entities[k],
            scene.cw,
            scene.ch,
            style.inset,
            style.label_top,
            style.label_height,
        )


@lru_cache(maxsize=256)
def lines_for(path, label, w, h, inset, top, height):
    limit = w * (1 - 2 * inset)
    avail = h * (1 - top - 0.065)
    # Favour a balanced two-line title over shrinking four Han characters.
    choices = [[label]]
    if len(label) > 3:
        choices.extend(
            [
                [label[:i].rstrip(), label[i:].lstrip()]
                for i in sorted(range(1, len(label)), key=lambda j: abs(j - len(label) / 2))
            ]
        )
    for size in range(round(h * height * 1.06), max(9, round(h * 0.082)) - 1, -1):
        f = ImageFont.truetype(path, size)
        for lines in choices:
            if size * (len(lines) * 1.16 - 0.16) > avail:
                continue
            if all(t and f.getlength(t) + 2 <= limit for t in lines):
                return lines, size
    raise ValueError("label does not fit measured card: " + label)


# Angular display numerals built from strokes. No original image pixels are composited.
def numeral(draw, digit, x, y, h, ink):
    w = round(h * 0.55)

    def poly(points):
        draw.polygon([(x + round(a * w), y + round(b * h)) for a, b in points], fill=ink)

    def rect(a, b, c, d):
        poly([(a, b), (c, b), (c, d), (a, d)])

    if digit == "1":
        poly(
            [
                (0.18, 0.11),
                (0.75, 0),
                (0.86, 0.02),
                (0.86, 1),
                (0.42, 1),
                (0.42, 0.18),
                (0.18, 0.23),
            ]
        )
    elif digit == "7":
        poly([(0, 0), (1, 0), (1, 0.06), (0.62, 1), (0.17, 1), (0.56, 0.07), (0, 0.07)])
    elif digit == "4":
        poly(
            [
                (0.12, 0),
                (0.5, 0),
                (0.38, 0.67),
                (0.58, 0.67),
                (0.58, 0),
                (1, 0),
                (1, 1),
                (0.58, 1),
                (0.58, 0.75),
                (0, 0.75),
            ]
        )
    else:
        if digit in "02356789":
            rect(0, 0, 1, 0.07)
        if digit in "0235689":
            rect(0, 0.93, 1, 1)
        if digit in "235689":
            rect(0, 0.45, 1, 0.52)
        if digit in "05689":
            rect(0, 0, 0.42, 0.5)
        if digit in "0268":
            rect(0, 0.47, 0.42, 1)
        if digit in "02389":
            rect(0.58, 0, 1, 0.5)
        if digit in "035689":
            rect(0.58, 0.47, 1, 1)


@lru_cache(maxsize=100)
def painted(spec, path, label, number, w, h, level):
    s = Style.model_validate_json(spec)
    aa = 3
    W, H = w * aa, h * aa
    im = Image.new("RGBA", (W, H))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(
        (0, 0, W - 1, H - 1),
        radius=W * s.radius,
        fill=s.fill,
        outline=s.stroke,
        width=max(2, round(W * 0.008)),
    )
    ink = tuple(
        round(a + (b - a) * level / 100)
        for a, b in zip(ImageColor.getrgb(s.text), ImageColor.getrgb(s.accent), strict=True)
    )
    x = round(W * s.inset)
    digits = f"{number:02}"
    nh = round(min(H * s.number_height, (W - 2 * x) / (0.65 * len(digits))))
    for i, t in enumerate(digits):
        numeral(d, t, x + round(i * 0.65 * nh), round(H * s.number_top), nh, ink)
    lines, size = lines_for(path, label, w, h, s.inset, s.label_top, s.label_height)
    f = ImageFont.truetype(path, size * aa)
    sw = max(1, round(size * aa * 0.026))
    for i, line in enumerate(lines):
        x0, y0, x1, y1 = d.textbbox((0, 0), line, font=f, stroke_width=sw)
        y = round(H * s.label_top + i * size * aa * 1.16)
        require(y + y1 - y0 < H and x + x1 - x0 < W, "glyph outside card")
        d.text((x - x0, y - y0), line, font=f, fill=s.text, stroke_width=sw, stroke_fill=s.text)
    return im.resize((w, h), Image.Resampling.LANCZOS)


def soften(card, dim, amount):
    if not amount:
        return card
    # Keep the outline clean while defocusing the ink inside it.
    out = card.filter(ImageFilter.GaussianBlur(card.width * amount * dim / 0.62))
    out.putalpha(card.getchannel("A"))
    return out
