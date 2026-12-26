"""Versioned group MP4 exports, with optional frame-aligned narration."""
import itertools
import json
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, StrictBool

from .assembly import OUTPUT_SIZE, frame, probe, run, sha


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["all", "changed", "single"]
    group_id: str | None = None
    include_audio: StrictBool = False


def current_groups(state):
    groups = state["groups"]
    order = [g["group_id"] for g in (state.get("board") or {}).get("groups", [])]
    order = list(dict.fromkeys([g for g in order if g in groups] + list(groups)))
    for index, key in enumerate(order, 1):
        g = groups[key]
        result = g.get("result") or {}
        yield key, f"{index}.mp4", result if g["status"] == "completed" else None


def audio_source(root):
    """Only use the project's owned recording, never a client-supplied path."""
    try:
        brief = json.loads((root / "brief.json").read_bytes())
        name = brief.get("audio")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:wav|mp3|m4a)", name):
            return None
        p = (root / name).resolve()
        return p if p.is_relative_to(root.resolve()) and p.is_file() else None
    except (OSError, ValueError, TypeError):
        return None


def interval(state, key):
    """Match renderer frame rounding, so concatenated clips stay aligned."""
    ids = set(state["groups"][key].get("shot_ids", []))
    board = state.get("board") or {}
    if not ids:
        ids = set(next((g.get("shot_ids", []) for g in board.get("groups", [])
                        if g["group_id"] == key), []))
    shots = sorted((x for x in board.get("shots", []) if x["shot_id"] in ids),
                   key=lambda x: x["start_ms"])
    if not shots or {x["shot_id"] for x in shots} != ids:
        raise ValueError(f"{key} 缺少分镜时间轴，无法截取口播")
    start, end = shots[0]["start_ms"], shots[-1]["end_ms"]
    if start < 0 or frame(end) <= frame(start) or any(
        x["end_ms"] <= x["start_ms"] for x in shots
    ) or any(a["end_ms"] != b["start_ms"] for a, b in itertools.pairwise(shots)):
        raise ValueError(f"{key} 分镜时间轴不连续")
    return {"start_ms": start, "end_ms": end, "start_frame": frame(start), "end_frame": frame(end)}


def history(root, include_audio):
    """Voice batches are separate from legacy silent batch directories."""
    pattern = "voice-batch-*/manifest.json" if include_audio else "batch-*/manifest.json"
    last = None
    records = {}
    for manifest in sorted((root / "exports").glob(pattern)):
        try:
            batch = json.loads(manifest.read_bytes())
            if bool(batch.get("include_audio", False)) != include_audio:
                continue
            entries = batch["files"]
            for entry in entries:
                records[entry["group_id"]] = dict(entry, exported_at=batch["created_at"])
            last = {"directory": str(manifest.parent), "created_at": batch["created_at"],
                    "count": len(entries), "mode": batch["mode"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return records, last


def status(root, state, include_audio=False, *, audio=None, audio_digest=None):
    """Only completed, atomically published batches form export history."""
    root = Path(root)
    if include_audio:
        audio = audio or audio_source(root)
        if audio and audio_digest is None:
            audio_digest = sha(audio)
    records, last = history(root, include_audio)
    rows = {}
    for key, name, result in current_groups(state):
        old = records.get(key, {})
        current = result and result.get("preview_artifact_id")
        ready = bool(current)
        same = ready and current == old.get("source_sha256", old.get("sha256")) and name == old.get("filename") and old.get("size") == list(OUTPUT_SIZE)
        if include_audio:
            try:
                span = interval(state, key)
            except (ValueError, TypeError, KeyError):
                span = None
            ready = bool(ready and audio and span)
            same = bool(ready and same and old.get("audio_sha256") == audio_digest
                        and all(old.get(k) == v for k, v in span.items()))
        rows[key] = {"filename": name, "ready": ready, "current_attempt_id": (result or {}).get("attempt_id"),
                     "exported_attempt_id": old.get("attempt_id"), "exported_at": old.get("exported_at"),
                     "status": "waiting" if not ready else "current" if same else "changed" if old else "new"}
    return {"groups": rows, "ready": sum(r["ready"] for r in rows.values()),
            "pending": sum(r["status"] in ("new", "changed") for r in rows.values()),
            "total": len(rows), "last": last, "include_audio": include_audio}


def status_bundle(root, state):
    root = Path(root)
    audio = audio_source(root)
    return dict(status(root, state), audio_available=bool(audio),
                with_audio=status(root, state, True, audio=audio))


def mux_narration(source, audio, target, span):
    """Keep the validated video bitstream and add precisely trimmed AAC."""
    first, last = span["start_frame"], span["end_frame"]
    duration = (last - first) / 30
    start = first / 30
    if duration <= 0:
        raise ValueError("视频片段没有有效帧")
    try:
        original = next(v for v in probe(source) if v["codec_type"] == "video")
        if abs(float(original["duration"]) - duration) > 0.051:
            raise ValueError("分组视频时长与时间轴不一致，请重新渲染")
        # The final video frame can round beyond the original recording by a
        # fraction of a frame. Pad silence only to the exact video duration.
        af = (f"asetpts=PTS-STARTPTS,atrim=start={start:.9f}:duration={duration:.9f},"
              f"asetpts=PTS-STARTPTS,apad=whole_dur={duration:.9f},atrim=duration={duration:.9f}")
        run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y",
            "-format_whitelist", "mov", "-protocol_whitelist", "file", "-i", str(source),
            "-format_whitelist", "mov,mp3,wav", "-protocol_whitelist", "file", "-i", str(audio),
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", af,
            "-c:a", "aac", "-b:a", "192k", "-map_metadata", "-1",
            "-movflags", "+faststart", str(target))
        streams = probe(target)
        (video,) = [v for v in streams if v["codec_type"] == "video"]
        (voice,) = [v for v in streams if v["codec_type"] == "audio"]
        if (abs(float(video["duration"]) - duration) > 0.051
                or abs(float(voice["duration"]) - float(video["duration"])) > 0.051
                or abs(float(voice.get("start_time") or 0)) > 0.05
                or (original.get("nb_frames") and video.get("nb_frames") != original["nb_frames"])):
            raise ValueError("导出后的音画时长不匹配")
    except (subprocess.SubprocessError, StopIteration, KeyError, TypeError, OSError) as exc:
        raise ValueError("口播音轨封装失败，请检查 FFmpeg 与原始录音") from exc


def normalize_video(source, target):
    """Reuse native 1080p video; upscale only previously rendered smaller clips."""
    try:
        stream = next(v for v in probe(source) if v["codec_type"] == "video")
        if (stream["width"], stream["height"]) == OUTPUT_SIZE:
            return source
        width, height = OUTPUT_SIZE
        run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y",
            "-format_whitelist", "mov", "-protocol_whitelist", "file", "-i", str(source),
            "-map", "0:v:0", "-an", "-vf", f"scale={width}:{height}:flags=lanczos,setsar=1",
            "-c:v", "libx264", "-crf", "17", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(target))
        video = next(v for v in probe(target) if v["codec_type"] == "video")
        if ((video["width"], video["height"]) != OUTPUT_SIZE
                or video.get("nb_frames") != stream.get("nb_frames")):
            raise ValueError("1080P 导出视频校验失败，请重新渲染")
        return target
    except (subprocess.SubprocessError, StopIteration, KeyError, TypeError, OSError) as exc:
        raise ValueError("1080P 视频转换失败，请检查 FFmpeg 或重新渲染") from exc


def export(root, state, request):
    root = Path(root).resolve(strict=True)
    audio = audio_source(root) if request.include_audio else None
    if request.include_audio and not audio:
        raise ValueError("本项目未导入口播录音，不能导出有声片段")
    audio_digest = sha(audio) if audio else None
    prior = status(root, state, request.include_audio, audio=audio, audio_digest=audio_digest)
    if (request.mode == "single") != bool(request.group_id):
        raise ValueError("请选择要导出的组")
    if request.mode == "all" and prior["ready"] != prior["total"]:
        raise ValueError("仍有未完成的组，请等待制作完成或仅导出已更新的组")
    selected = []
    for key, name, result in current_groups(state):
        if request.mode == "single" and key != request.group_id:
            continue
        if request.mode == "changed" and prior["groups"][key]["status"] not in ("new", "changed"):
            continue
        if not result:
            continue
        attempt = result["attempt_id"]
        expected = result["preview_artifact_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", attempt) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError(f"{key} 的视频版本信息无效")
        source = (root / attempt / "media" / "preview.mp4").resolve()
        if not source.is_relative_to(root) or not source.is_file():
            raise ValueError(f"{key} 的视频文件不存在")
        entry = {"group_id": key, "filename": name, "attempt_id": attempt,
                 "source_sha256": expected, "sha256": expected}
        if audio:
            entry.update(interval(state, key), audio_sha256=audio_digest)
        selected.append((source, entry))
    if not selected:
        raise ValueError("没有可导出的新片段" if request.mode == "changed" else "没有可导出的已完成片段")

    parent = root / "exports"
    parent.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    prefix = "voice-batch-" if audio else "batch-"
    dest = parent / (prefix + now.strftime("%Y%m%dT%H%M%S%fZ-") + uuid4().hex[:8])
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=parent) as tmp:
        staging = Path(tmp) / "batch"
        staging.mkdir()
        for source, entry in selected:
            target = staging / entry["filename"]
            if sha(source) != entry["source_sha256"]:
                raise ValueError(f"{entry['group_id']} 的视频内容与当前版本不一致，请重新渲染")
            normalized = normalize_video(source, Path(tmp) / entry["filename"])
            if audio:
                mux_narration(normalized, audio, target, entry)
            else:
                shutil.copyfile(normalized, target)
            if sha(source) != entry["source_sha256"]:
                raise ValueError(f"{entry['group_id']} 的视频内容与当前版本不一致，请重新渲染")
            entry["size"] = list(OUTPUT_SIZE)
            entry["sha256"] = sha(target)
            if not audio and entry["sha256"] != sha(normalized):
                raise ValueError("视频导出文件校验失败，请重试")
        if audio and sha(audio) != audio_digest:
            raise ValueError("导出期间口播录音发生变化，请重试")
        manifest = {"schema": "group_export.v1", "created_at": now.isoformat(), "mode": request.mode,
                    "workflow_id": state["workflow_id"], "include_audio": request.include_audio,
                    "files": [entry for _, entry in selected]}
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf8")
        staging.rename(dest)
    return {"directory": str(dest), "files": manifest["files"], "created_at": manifest["created_at"],
            "include_audio": request.include_audio}
