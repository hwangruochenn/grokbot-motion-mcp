"""Read only the selected M1 revision. Never use visual audio."""

import sqlite3
from contextlib import closing

from PIL import ImageDraw, ImageFont

from ..projects.assets import _checked_path
from ..projects.workflow import IntentRun, ProjectStore
from . import coverage, require


def bind(root, scene, manifest):
    p = scene.p
    store = ProjectStore(root)
    proj = store.load(p.source_revision)
    require(proj.id == p.project_id and proj.revision == p.source_revision, "M1 project mismatch")
    require(
        proj.confirmed and proj.subtitles and p.end_ms <= proj.duration_ms,
        "missing confirmed audio/subtitles or group beyond recording",
    )
    with closing(sqlite3.connect(store.db)) as db:
        row = db.execute(
            "SELECT result FROM intent_runs WHERE source_revision=? AND id=?",
            (proj.revision, p.intent_run_id),
        ).fetchone()
    require(row, "missing M2 run for revision")
    run = IntentRun.model_validate_json(row[0])
    require(
        (run.project_id, run.source_revision, run.audio_sha256)
        == (proj.id, proj.revision, proj.audio.sha256),
        "intent/audio mismatch",
    )
    shots = [
        v
        for v in proj.visuals or []
        if v.timeline.start_ms < p.end_ms and v.timeline.end_ms > p.start_ms
    ]
    require(
        len(shots) == 1
        and shots[0].timeline.start_ms <= p.start_ms
        and shots[0].timeline.end_ms >= p.end_ms,
        "missing continuous base, split group at visual cuts",
    )
    shot = shots[0]
    require(shot.kind == p.base_kind and shot.kind != "empty", "missing or mismatched base")
    require("base" not in p.locks or shot.locked, "M1 base is not locked")
    w, h = scene.size
    manifest["visual"] = shot.model_dump()
    manifest["audio_sha256"] = proj.audio.sha256
    if shot.kind == "background":
        require(shot.color, "missing background color")
        base = ["-f", "lavfi", "-i", f"color=c=0x{shot.color[1:]}:s={w}x{h}:r={scene.fps}"]
    else:
        require(shot.asset, "missing base media")
        path = _checked_path(store.root, shot.asset)
        if shot.kind == "image":
            base = ["-loop", "1", "-framerate", str(scene.fps), "-i", path]
        else:
            require(shot.source, "missing source range")
            offset = shot.source.start_ms + p.start_ms - shot.timeline.start_ms
            require(offset + p.end_ms - p.start_ms <= shot.source.end_ms, "source too short")
            base = ["-ss", str(offset / 1000), "-i", path]
    audio = [
        "-ss",
        str(p.start_ms / 1000),
        "-t",
        str((p.end_ms - p.start_ms) / 1000),
        "-i",
        _checked_path(store.root, proj.audio),
    ]
    cues = [
        (scene.local(s.start_ms - p.start_ms), scene.local(s.end_ms - p.start_ms), s.text.strip())
        for s in proj.subtitles
        if s.start_ms < p.end_ms and s.end_ms > p.start_ms
    ]
    font = ImageFont.truetype(scene.font, max(16, round(h * 0.054)))
    for start, end, label in cues:
        coverage(scene.font, label)
        require(
            start < end and label and font.getlength(label) < w * 0.92 and font.size < h * 0.14,
            "caption too long or short, split/reflow subtitles",
        )

    def captions(index, layer):
        active = [label for start, end, label in cues if start <= index < end]
        require(len(active) <= 1, "overlapping subtitles")
        if active:
            ImageDraw.Draw(layer).text(
                (w // 2, round(h * 0.88)),
                active[0],
                font=font,
                anchor="mm",
                fill="white",
                stroke_width=max(1, h // 240),
                stroke_fill="black",
            )
        return layer

    return base, audio, captions
