"""Trusted, local assembly. Only server-built manifests enter this module."""

import hashlib
import json
import re
import subprocess
import zipfile
from fractions import Fraction
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

OUTPUT_SIZE = (1920, 1080)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class File(Strict):
    artifact_id: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Segment(File):
    segment_id: str
    revision_id: str
    start_ms: int
    end_ms: int
    source_in_ms: Literal[0] = 0
    source_out_ms: int
    approved: Literal[True]
    locked: Literal[True]
    kind: Literal["composited_clip", "transparent_layer"] = "composited_clip"
    captions_baked: bool = True
    source_actions: list[dict]
    actions: list[dict]
    direction: str = ""


class Request(Strict):
    schema_version: Literal["assembly_request.v1"] = "assembly_request.v1"
    project_id: str
    workflow_run_id: str
    manifest_revision: int
    assembly_id: str
    output: dict = {"width": OUTPUT_SIZE[0], "height": OUTPUT_SIZE[1], "fps": 30, "format": "mp4"}
    segments: list[Segment] = Field(min_length=1)
    audio: File | None
    silent: bool
    base: File | None = None
    subtitles: File
    subtitle_mode: Literal["already_baked", "soft_srt"] = "already_baked"
    assets: list[File] = []
    style: dict
    constraints: list[str] = ["preserve_locked_content", "preserve_voice_timing"]


class Agent(Protocol):
    def plan(self, summary: dict) -> Literal["assemble", "stop"]: ...
    def review(self, checks: dict) -> Literal["accept", "stop"]: ...


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def path_for(root, name):
    if not re.fullmatch(
        r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:mp4|mov|wav|mp3|m4a|srt|png|jpg|webm)", name
    ):
        raise ValueError("非法媒体引用")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("缺少素材，请重新导入 " + name)
    return path


def files(root, m):
    end = 0
    if m.silent == bool(m.audio) or m.output != Request.model_fields["output"].default:
        raise ValueError("请确认音轨和输出规格")
    for p in m.segments:
        if p.captions_baked != (m.subtitle_mode == "already_baked"):
            raise ValueError("Subtitle mode mismatch")
        if p.start_ms != end or p.end_ms <= end or p.source_out_ms != p.end_ms - end:
            raise ValueError(p.segment_id + " 时间不连续，请修复边界")
        end = p.end_ms
        if p.kind == "transparent_layer" and not m.base:
            raise ValueError("透明层需要底片")
    out = {}
    for a in [*m.segments, m.audio, m.base, m.subtitles, *m.assets]:
        if a:
            path = path_for(root, a.artifact_id)
            if sha(path) != a.sha256:
                raise ValueError("素材发生变化，请重新锁定 " + a.artifact_id)
            out[a.artifact_id] = path
    return out


def package(root, m, folder):
    with zipfile.ZipFile(folder / "package.tmp", "w") as z:
        z.writestr("request.json", encode(m.model_dump()))
        for name, path in files(root, m).items():
            z.write(path, name)
    (folder / "package.tmp").replace(folder / "handoff.zip")


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, timeout=240).stdout


def probe(path):
    return json.loads(
        run(
            "ffprobe",
            "-v",
            "error",
            "-format_whitelist",
            "mov,mp3,wav,png_pipe,jpeg_pipe,matroska,webm",
            "-protocol_whitelist",
            "file",
            "-show_streams",
            "-of",
            "json",
            str(path),
        )
    )["streams"]


def frame(ms):
    return (ms * 30 + 500) // 1000


def compose(root, m, folder, agent: Agent | None = None, *, preview=False):
    refs = files(root, m)
    data = m.model_dump()
    key = hashlib.sha256(encode(data)).hexdigest()
    result = {
        "schema_version": "assembly_result.v1",
        "assembly_id": m.assembly_id,
        "manifest_revision": m.manifest_revision,
        "request_sha256": key,
        "status": "failed",
        "artifact_id": None,
        "sha256": None,
        "checks": {},
        "errors": [],
        "attempts": [],
        "segments": data["segments"],
        "mode": "agent" if agent else "local",
    }
    args = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y"]
    filters = []
    inputs = []

    def add(a):
        args.extend(
            [
                "-format_whitelist",
                "mov,mp3,wav,matroska,webm",
                "-protocol_whitelist",
                "file",
                "-i",
                str(refs[a.artifact_id]),
            ]
        )
        inputs.append(a)
        return len(inputs) - 1

    target = folder / "pending.mp4"
    current = "全片"
    try:
        if (
            agent
            and agent.plan(
                {
                    "frames": frame(m.segments[-1].end_ms),
                    "segments": len(m.segments),
                    "audio": bool(m.audio),
                    "silent": m.silent,
                    "timeline": [
                        [p.start_ms, p.end_ms, p.kind, p.locked, p.captions_baked]
                        for p in m.segments
                    ],
                }
            )
            != "assemble"
        ):
            raise ValueError("Agent 未批准技术方案")
        for i, s in enumerate(m.segments):
            current = s.segment_id
            n = frame(s.end_ms) - frame(s.start_ms)
            video = next(v for v in probe(refs[s.artifact_id]) if v["codec_type"] == "video")
            if n <= 0 or abs(float(video["duration"]) * 1000 - s.source_out_ms) > 50:
                raise ValueError("片段长度异常，请重新渲染")
            idx = add(s)
            chain = f"[{idx}:v]setpts=PTS-STARTPTS,fps=30,scale={OUTPUT_SIZE[0]}:{OUTPUT_SIZE[1]}:flags=lanczos,setsar=1,tpad=stop_mode=clone:stop=2,trim=end_frame={n},setpts=PTS-STARTPTS"
            if s.kind == "transparent_layer":
                b = add(m.base)
                filters.extend(
                    [
                        chain + f"[fg{i}]",
                        f"[{b}:v]fps=30,trim=start_frame={frame(s.start_ms)}:end_frame={frame(s.end_ms)},setpts=PTS-STARTPTS,scale={OUTPUT_SIZE[0]}:{OUTPUT_SIZE[1]}:flags=lanczos[bg{i}]",
                    ]
                )
                chain = f"[bg{i}][fg{i}]overlay=shortest=1"
            filters.append(chain + f",format=yuv420p[v{i}]")
        current = "全片"
        filters.append(
            "".join(f"[v{i}]" for i in range(len(m.segments)))
            + f"concat=n={len(m.segments)}:v=1:a=0[out]"
        )
        tracks = []
        if m.audio:
            a = add(m.audio)
            tracks = ["-map", f"{a}:a:0", "-c:a", "aac", "-af", "asetpts=PTS-STARTPTS"]
        if m.subtitle_mode == "soft_srt":
            args.extend(
                [
                    "-f",
                    "srt",
                    "-protocol_whitelist",
                    "file",
                    "-i",
                    str(refs[m.subtitles.artifact_id]),
                ]
            )
            tracks.extend(
                ["-map", f"{len(inputs)}:s:0", "-c:s", "mov_text", "-disposition:s:0", "default"]
            )
        args += [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            *tracks,
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-crf",
            "17",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-movflags",
            "+faststart",
            str(target),
        ]
        result["command"] = args
        for attempt in (1, 2):
            result["attempts"].append(attempt)
            try:
                run(*args)
                break
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    raise
        streams = probe(target)
        (v,) = [x for x in streams if x["codec_type"] == "video"]
        audio = [x for x in streams if x["codec_type"] == "audio"]
        diff = (
            round(1000 * (float(audio[0]["duration"]) - float(v["duration"])), 2) if audio else None
        )
        total = frame(m.segments[-1].end_ms)
        raw = run(
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(target),
            "-vf",
            f"select='eq(n,0)+eq(n,{total - 1})',scale=1:1",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        )
        checks = result["checks"] = {
            "frames": int(v["nb_frames"]),
            "expected_frames": total,
            "size": [v["width"], v["height"]],
            "fps": float(Fraction(v["avg_frame_rate"])),
            "audio_tracks": len(audio),
            "av_error_ms": diff,
            "tolerance_ms": 50,
            "decoded_edges": len(raw) // 3,
            "duration_ms": round(float(v["duration"]) * 1000),
        }
        if (
            checks["frames"] != total
            or checks["size"] != list(OUTPUT_SIZE)
            or checks["fps"] != 30
            or len(audio) != int(bool(m.audio))
            or abs(diff or 0) > 50
            or len(raw) != 6
            or abs(checks["duration_ms"] - m.segments[-1].end_ms) > 34
        ):
            raise ValueError("校验失败，请核对分镜和主音轨时长")
        if agent and agent.review(dict(checks)) != "accept":
            raise ValueError("Agent 未接受校验结果")
        files(root, m)
        final = folder / ("preview.mp4" if preview else "final.mp4")
        target.replace(final)
        result.update(
            status="preview_ready" if preview else "export_verified",
            artifact_id=final.relative_to(root).as_posix(),
            sha256=sha(final),
        )
    except Exception as exc:  # noqa: BLE001 - report provider and media errors
        result["errors"].append(
            {
                "segment_id": current,
                "message": str(exc)
                if isinstance(exc, ValueError)
                else type(exc).__name__ + " 请检查媒体格式后重试",
            }
        )
    finally:
        target.unlink(missing_ok=True)
    return result
