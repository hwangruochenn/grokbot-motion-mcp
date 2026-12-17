"""Render one approved group into a fresh directory."""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

from PIL import Image

from . import OPS, Plan, Scene, require


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "duplicate JSON key")
    return dict(pairs)


def execute(args):
    result = subprocess.run(args, capture_output=True, timeout=300, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace")[-2000:])
    return result.stdout


def run(plan, out, root=None, size=(1280, 720), fps=60, font=None, style=None, *, background=False):
    out.mkdir(parents=True, exist_ok=False)
    m = {
        "style": "jade-01",
        "components": dict.fromkeys(OPS, "1.0"),
        "size": size,
        "fps": fps,
        "warnings": [],
        "stage": "plan",
        "status": "failed",
    }
    try:
        raw = plan.read_bytes()
        m["sha256"] = hashlib.sha256(raw).hexdigest()
        p = Plan(**json.loads(raw, object_pairs_hook=unique))
        m.update(p.model_dump(exclude={"actions", "entities"}))
        m["status"] = "failed"
        (out / "plan.json").write_bytes(raw)
        m["stage"] = "layout"
        spec = None
        if style:
            from .styles import Style

            data = style.read_bytes()
            spec = Style.model_validate_json(data)
            m.update(
                style=spec.family,
                style_sha256=hashlib.sha256(data).hexdigest(),
                source_clip_sha256=spec.source_sha256,
                style_renderer_sha256=hashlib.sha256(
                    Path(__file__).with_name("styles.py").read_bytes()
                ).hexdigest(),
            )
            (out / "style.json").write_bytes(data)
        scene = Scene(p, size, fps, font, spec)
        n = scene.count
        m.update(
            first_frame=scene.first,
            frames=n,
            font=str(scene.font),
            renderer_hash=hashlib.sha256(
                Path(__file__).with_name("__init__.py").read_bytes()
            ).hexdigest(),
            actions={
                a.action_id: [scene.local(a.start_ms), scene.local(a.end_ms)] for a in p.actions
            },
            overlay="rgba/%06d.png",
            video="preview.mp4",
            keyframes={},
        )
        m["stage"] = "source"
        w, h = size
        if root is None:
            require(
                (
                    background
                    or (p.project_id == "demo" and p.source_revision == p.intent_run_id == 0)
                )
                and p.base_kind == "background",
                "missing --project for M1 source",
            )
            base = ["-f", "lavfi", "-i", f"color=c=0x112435:s={w}x{h}:r={fps}"]
            audio = []
            captions = None
            m["warnings"].append("Silent demo. Synthetic background and manual timing.")
        else:
            from .source import bind

            base, audio, captions = bind(root, scene, m)
            (out / "burn").mkdir()
        m["stage"] = "overlay"
        (out / "rgba").mkdir()
        keys = {
            0,
            n - 1,
            *(scene.local(t) for t in (1400, 1800, 2600, 2675, 2900, 6200, 6450, 6700)),
        }
        for a in p.actions:
            keys.update([scene.local(a.start_ms), scene.local(a.end_ms)])
        for i in range(n):
            state = {} if i == n - 1 else None
            layer, boxes = scene.render_frame(i, state)
            if state is not None:
                m["exit_objects"] = state
            layer.save(out / "rgba" / f"{i:06}.png", compress_level=1)
            if i in keys:
                m["keyframes"][str(i)] = {"boxes": boxes, "file": f"frame-{i}.png"}
                if boxes and not (out / "light.png").exists() and len(boxes) == len(scene.ids):
                    Image.alpha_composite(Image.new("RGBA", size, "#ebe5db"), layer).save(
                        out / "light.png"
                    )
            if captions:
                captions(i, layer).save(out / "burn" / f"{i:06}.png", compress_level=1)
        m["stage"] = "compose"
        pattern = out / ("burn" if captions else "rgba") / "%06d.png"
        execute(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                *base,
                "-framerate",
                str(fps),
                "-i",
                pattern,
                *audio,
                "-filter_complex",
                f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=PTS-STARTPTS[bg];[bg][1:v]overlay=shortest=1:format=auto,format=yuv420p[v]",
                "-map",
                "[v]",
                *(["-map", "2:a:0", "-c:a", "aac", "-b:a", "192k"] if audio else ["-an"]),
                "-c:v",
                "libx264",
                "-crf",
                "16",
                "-preset",
                "veryfast",
                "-movflags",
                "+faststart",
                out / "preview.mp4",
            ]
        )
        m["stage"] = "probe"
        streams = json.loads(
            execute(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_type,codec_name,width,height,avg_frame_rate,nb_read_frames,duration",
                    "-of",
                    "json",
                    out / "preview.mp4",
                ]
            )
        )["streams"]
        m["streams"] = streams
        require(int(streams[0]["nb_read_frames"]) == n, "unexpected decoded frame count")
        require(len(streams) == 1 + bool(audio), "missing audio")
        if audio:
            require(
                abs(float(streams[1]["duration"]) - (p.end_ms - p.start_ms) / 1000) < 0.05,
                "incorrect audio length",
            )
        indices = sorted(map(int, m["keyframes"]))
        select = "+".join(f"eq(n\\,{i})" for i in indices)
        execute(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                out / "preview.mp4",
                "-vf",
                "select=" + select,
                "-fps_mode",
                "passthrough",
                "-start_number",
                "0",
                out / "key-%d.png",
            ]
        )
        for j, i in enumerate(indices):
            (out / f"key-{j}.png").rename(out / f"frame-{i}.png")
        m.update(status="preview_ready", stage="done")
    except Exception as exc:
        m["error"] = str(exc)
        raise
    finally:
        (out / "manifest.json").write_text(
            json.dumps(m, ensure_ascii=False, indent=2), encoding="utf8"
        )
    return m


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project", type=Path)
    parser.add_argument("--font")
    parser.add_argument("--style", type=Path)
    parser.add_argument("--size", type=int, nargs=2, default=(1280, 720))
    parser.add_argument("--fps", type=int, default=60)
    args = parser.parse_args()
    try:
        run(args.plan, args.output, args.project, tuple(args.size), args.fps, args.font, args.style)
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError) as error:
        parser.error(str(error))
    print(args.output / "preview.mp4")
