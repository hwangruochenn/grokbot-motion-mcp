from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from perihelion.render import Plan, Scene
from perihelion.render.extract_style import measure
from perihelion.render.styles import Style

DOCS = Path(__file__).resolve().parents[1] / "docs"


def example():
    return Plan.model_validate_json((DOCS / "m6_example.json").read_bytes())


def style():
    return Style.model_validate_json((DOCS / "step_directory.style.json").read_bytes())


def test_measured_layout():
    img = Image.new("RGB", (700, 400), "#556677")
    draw = ImageDraw.Draw(img)
    for x in [40, 200, 360, 520]:
        draw.rounded_rectangle((x, 100, x + 139, 299), 13, "#171719")
        draw.rectangle((x + 20, 120, x + 60, 179), "#ffffff")
        draw.rectangle((x + 20, 220, x + 85, 246), "#ffffff")
    spec = measure(np.array(img, dtype=np.int16))
    assert len(spec["sample_boxes"]) == 4
    assert spec["aspect"] == pytest.approx(0.7, abs=0.03)
    assert spec["fill"] == "#171719"
    assert spec["number_height"] == pytest.approx(0.30, abs=0.03)


def test_reject_blank():
    with pytest.raises(ValueError):
        measure(np.zeros((100, 200, 3), dtype=np.int16))


@pytest.mark.parametrize(
    "field,value", [("fill", "red"), ("gap", -1), ("dim_blur", 1), ("family", "invented")]
)
def test_invalid_styles(field, value):
    with pytest.raises(ValueError):
        Style.model_validate({**style().model_dump(), field: value})


@pytest.mark.parametrize("width", [960, 1280, 1920])
def test_timing_and_focus(width):
    p = example()
    size = (width, width * 9 // 16)
    before = p.model_dump_json()
    regular = Scene(p, size, 30)
    scene = Scene(p, size, 30, style=style())
    assert regular.events == scene.events and scene.count == 240
    assert scene.render_frame(0)[0].getbbox() is None
    for i in [43, 50, 56, 66, 81, 125, 191, 204, 239]:
        im, boxes = scene.render_frame(i)
        assert list(boxes) == list(regular.render_frame(i)[1])
        assert im.getbbox()[3] < size[1] * 0.78
    assert p.model_dump_json() == before
    x, y, r, b = boxes["e2"]
    assert r - x > boxes["e1"][2] - boxes["e1"][0]
    rgb = np.asarray(im.crop((x, y, r, b)), dtype=np.int16)
    assert ((rgb[:, :, 2] - rgb[:, :, 1] > 40) & (rgb[:, :, 2] > 240)).sum() > 100


def test_overlong_label():
    p = example()
    p.entities["e1"] = "项目" * 40
    with pytest.raises(ValueError, match="label"):
        Scene(p, style=style())
