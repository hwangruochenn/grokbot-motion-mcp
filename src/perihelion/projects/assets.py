"""Keep project-local media and execute validated audio edits with FFmpeg."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import wave
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field

from .alignment import StrictModel, TimeRange

SAMPLE_RATE = 48_000
SAMPLES_PER_MS = SAMPLE_RATE // 1000


class Asset(StrictModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    path: str
    original_name: str
    kind: Literal["audio", "video", "image"]
    duration_ms: int | None
    width: int | None = None
    height: int | None = None
    frame_rate: str | None = None
    has_audio: bool


class Repair(StrictModel):
    line_id: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    replacement_file: str = Field(min_length=1)
    replacement_span: TimeRange | None = None


class RepairPlan(StrictModel):
    audio_sha256: str
    edits: list[Repair] = Field(min_length=1, max_length=50)


class AppliedRepair(StrictModel):
    line_id: str
    start_ms: int
    end_ms: int
    replacement: Asset
    replacement_span: TimeRange


def _native_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    prefix = "\\\\?\\"
    if absolute.startswith(prefix):
        return path
    if absolute.startswith("\\\\"):
        return Path(prefix + "UNC\\" + absolute[2:])
    return Path(prefix + absolute)


def _run(executable: str, args: list[str], cwd: Path | None = None) -> bytes:
    try:
        result = subprocess.run([executable, *args], capture_output=True, check=False, cwd=cwd)
    except FileNotFoundError as exc:
        raise ValueError(f"{executable} is required on PATH") from exc
    if result.returncode:
        raise ValueError(f"{executable}: {result.stderr.decode('utf-8', errors='replace').strip()}")
    return result.stdout


def import_asset(root: Path, source: Path, kind: Literal["audio", "video", "image"]) -> Asset:
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    suffix = source.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = ""
    with TemporaryDirectory(dir=media) as working:
        copy = Path(working) / f"input{suffix}"
        digest = hashlib.sha256()
        with source.open("rb") as reader, copy.open("wb") as writer:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                digest.update(block)
                writer.write(block)
        sha256 = digest.hexdigest()
        relative = f"media/{sha256}{suffix}"
        destination = root / relative
        info = json.loads(
            _run(
                "ffprobe",
                [
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                    "-i",
                    str(copy),
                ],
            )
        )
        audio = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
        video = next(
            (
                s
                for s in info["streams"]
                if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
            ),
            None,
        )
        stream = audio if kind == "audio" else video
        if stream is None:
            raise ValueError(f"{source.name} does not have a {kind} stream")
        duration = None
        if kind != "image":
            for value in (stream.get("duration"), info.get("format", {}).get("duration")):
                try:
                    duration = int(Decimal(str(value)) * 1000)
                except (InvalidOperation, ValueError, OverflowError):
                    continue
                if duration > 0:
                    break
            if not duration or duration < 0:
                raise ValueError(f"{source.name} has no usable duration")
        elif info.get("format", {}).get("format_name", "").split(",")[0] not in (
            "image2",
            "png_pipe",
            "jpeg_pipe",
            "webp_pipe",
            "bmp_pipe",
            "tiff_pipe",
        ):
            raise ValueError(f"{source.name} must be a still image")
        asset = Asset(
            sha256=sha256,
            path=relative,
            original_name=source.name,
            kind=kind,
            duration_ms=duration,
            has_audio=audio is not None,
            width=stream.get("width"),
            height=stream.get("height"),
            frame_rate=stream.get("avg_frame_rate") if kind == "video" else None,
        )
        if not _native_path(destination).exists():
            _native_path(copy).replace(_native_path(destination))
        _checked_path(root, asset)
        return asset


def _checked_path(root: Path, asset: Asset) -> Path:
    path = _native_path(root / asset.path).resolve()
    if path.parent != _native_path(root / "media").resolve():
        raise ValueError("asset must be inside the project's media directory")
    with _native_path(path).open("rb") as reader:
        if hashlib.file_digest(reader, "sha256").hexdigest() != asset.sha256:
            raise ValueError(f"project media was modified: {asset.path}")
    return _native_path(path)


def apply_repairs(root: Path, recording: Asset, edits: list[AppliedRepair]) -> Asset:
    if recording.duration_ms is None:
        raise ValueError("recording has no duration")
    inputs = [recording, *(edit.replacement for edit in edits)]
    args = ["-nostdin", "-v", "error"]
    for asset in inputs:
        _checked_path(root, asset)
        args += ["-protocol_whitelist", "file,pipe", "-i", asset.path]
    graph = []
    spans = []
    cursor = 0
    for index, edit in enumerate(edits, 1):
        if cursor < edit.start_ms:
            spans.append((0, cursor, edit.start_ms))
        spans.append((index, edit.replacement_span.start_ms, edit.replacement_span.end_ms))
        cursor = edit.end_ms
    if cursor < recording.duration_ms:
        spans.append((0, cursor, recording.duration_ms))
    for index, (source, start, end) in enumerate(spans):
        graph.append(
            f"[{source}:a:0]aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo,"
            f"atrim=start_sample={start * SAMPLES_PER_MS}:end_sample={end * SAMPLES_PER_MS},"
            f"asetpts=N/SR/TB[p{index}]"
        )
    labels = "".join(f"[p{i}]" for i in range(len(spans)))
    graph.append(f"{labels}concat=n={len(spans)}:v=0:a=1[out]")
    expected = sum(end - start for _, start, end in spans)
    with TemporaryDirectory(dir=root) as working:
        output = Path(working) / "repaired.wav"
        _run(
            "ffmpeg",
            [
                *args,
                "-filter_complex",
                ";".join(graph),
                "-map",
                "[out]",
                "-c:a",
                "pcm_s16le",
                str(output.relative_to(root)),
            ],
            cwd=root,
        )
        with wave.open(str(output), "rb") as reader:
            if reader.getnframes() != expected * SAMPLES_PER_MS:
                raise ValueError("decoded audio differs from the requested edit duration")
        return import_asset(root, output, "audio")
