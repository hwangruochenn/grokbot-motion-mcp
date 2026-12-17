"""Stream M6 RGBA frames to FFmpeg. The directory study has its own preview skin."""

import subprocess
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .planner import preview_scene


@lru_cache(maxsize=24)
def face(path, n):
    return ImageFont.truetype(path, n)


def directory(scene, i, boxes):
    # Hand calibrated against step_directory: centred first item, row spreads, purple focus.
    im = Image.new("RGBA", scene.size)
    n = len(boxes)
    if not n:
        return im
    first = scene.events[0][0]
    last = max(e[0] for e in scene.events if e[2][-1] in scene.ids and hasattr(e[3], "stagger_ms"))
    t = min(1, max(0, (i - first) / max(1, last - first + 5)))
    shift = (1 - t * t * (3 - 2 * t)) * scene.step * (len(scene.ids) - 1) / 2
    focus = scene.p.exit_state.focus
    strength = max(
        [min(1, max(0, (i - a) / (b - a))) for a, b, _, p in scene.events if hasattr(p, "scale")]
        + [0]
    )
    for j, (k, (x, y, r, b)) in enumerate(boxes.items()):
        scale = (r - x) / scene.cw
        age = i - scene.events[j][0]
        w, h = round(164 * scale), round(209 * scale)
        card = Image.new("RGBA", (w, h))
        d = ImageDraw.Draw(card)
        d.rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=9, fill="#141419", outline="#484751", width=1
        )
        accent = "#b9a2ff" if k == focus and strength > 0 else "#f8f8ff"
        d.text(
            (w // 2, h * 0.32),
            f"{j + 1:02}",
            fill=accent,
            font=face("arialbd.ttf", round(69 * scale)),
            anchor="mm",
        )
        d.line((w * 0.13, h * 0.57, w * 0.87, h * 0.57), fill="#464451", width=2)
        d.text(
            (w // 2, h * 0.77),
            scene.p.entities[k],
            font=face(scene.font, round(26 * scale)),
            anchor="mm",
            fill="white",
        )
        a = min(1, age / 5) * (1 if k == focus else 1 - 0.68 * strength)
        card.putalpha(card.getchannel("A").point(lambda v, a=a: round(v * a)))
        left = round((x + r - w) / 2 + shift)
        top = round((y + b - h) / 2 + 54)
        if left < 0 or left + w > scene.size[0] or top < 0 or top + h > scene.size[1] * 0.78:
            raise ValueError("参考样式越界")
        im.alpha_composite(card, (left, top))
    return im


def video(ctx, plan, path, root=None, study=False, style=None):
    if study and style is not None:
        raise ValueError("choose one preview style")
    scene = preview_scene(plan, style=style)
    w, h = scene.size
    if root:
        from perihelion.render.source import bind

        base, audio, captions = bind(root, scene, {})
    else:
        if ctx.project_id != "demo":
            raise ValueError("真实项目必须指定目录")
        color = "343344" if study else "122539"
        base = ["-f", "lavfi", "-i", f"color=c=0x{color}:s={w}x{h}:r={scene.fps}"]
        audio = []

        def captions(i, layer):
            d = ImageDraw.Draw(layer)
            ms = i * 1000 / scene.fps + ctx.start_ms
            for text, end in ctx.summary.get("subtitles", []):
                if ms < end:
                    d.text(
                        (w / 2, h * 0.86),
                        text,
                        fill="white",
                        font=face(scene.font, 29),
                        anchor="mm",
                        stroke_width=1,
                        stroke_fill="#0b1220",
                    )
                    break
            for p in [] if "subtitles" in ctx.summary else ctx.phases:
                if p.line.start_ms <= ms < p.line.end_ms:
                    d.text(
                        (w / 2, h * 0.86),
                        p.line.text,
                        fill="white",
                        font=face(scene.font, 29),
                        anchor="mm",
                        stroke_width=1,
                        stroke_fill="#0b1220",
                    )
                    break
            if not study and style is None:
                d.text(
                    (w / 2, 361),
                    ctx.summary.get("label", "AGENT   /   核心模块"),
                    fill="#a4cdd9",
                    font=face(scene.font, 20),
                    anchor="mm",
                )
            return layer

    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        *base,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"{w}x{h}",
        "-r",
        str(scene.fps),
        "-i",
        "pipe:0",
        *audio,
        "-filter_complex",
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={scene.fps}[bg];[bg][1:v]overlay=shortest=1[out]",
        "-map",
        "[out]",
        *(["-map", "2:a", "-c:a", "aac"] if audio else []),
        "-frames:v",
        str(scene.count),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "17",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(path),
    ]
    keys = {}
    with subprocess.Popen(cmd, stdin=subprocess.PIPE) as proc:
        try:
            for i in range(scene.count):
                layer, boxes = scene.render_frame(i)
                if study:
                    layer = directory(scene, i, boxes)
                if i in (0, scene.count - 1) or any(i in (a, b) for a, b, *_ in scene.events):
                    keys[i] = list(boxes)
                proc.stdin.write(captions(i, layer).tobytes())
        finally:
            proc.stdin.close()
        if proc.wait(timeout=90):
            raise ValueError("FFmpeg 合成失败")
    return keys
