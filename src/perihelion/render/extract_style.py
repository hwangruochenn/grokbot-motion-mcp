"""Measure a row of flat numbered cards in a reference clip, with optional focus frame."""

import argparse
import hashlib
import subprocess
from pathlib import Path

import numpy as np

from . import require
from .styles import Style


def frame_rgb(path, ms):
    require(ms >= 0, "negative sample")
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-ss",
        str(ms / 1000),
        "-i",
        str(path.resolve()),
        "-frames:v",
        "1",
        "-vf",
        "scale=1280:-2",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    data = subprocess.run(cmd, check=True, capture_output=True, timeout=35).stdout
    require(bool(data), "no frame at requested time")
    return np.frombuffer(data, dtype=np.uint8).reshape(-1, 1280, 3).astype(np.int16)


def runs(mask, gap=0):
    intervals = []
    for a, b in np.where(np.diff(np.r_[False, mask, False]))[0].reshape(-1, 2).tolist():
        if intervals and a - intervals[-1][1] <= gap:
            intervals[-1][1] = b
        else:
            intervals.append([a, b])
    return intervals


def hexc(rgb):
    return "#" + "".join(f"{int(v):02x}" for v in rgb)


def measure(img, focus=None, boxes=None):
    img = np.asarray(img, dtype=np.int16)
    if focus is not None:
        focus = np.asarray(focus, dtype=np.int16)
    H, W, _ = img.shape
    if boxes is None:
        # Search dominant quantized colors for a row with a repeated width.
        pixels = img[H // 5 : 4 * H // 5 : 2, ::2].reshape(-1, 3)
        codes = (pixels[:, 0] // 8) * 1024 + (pixels[:, 1] // 8) * 32 + pixels[:, 2] // 8
        rows = []
        counts = np.bincount(codes)
        for code in np.argsort(counts)[-8:]:
            if not counts[code]:
                continue
            base = np.median(pixels[codes == code], axis=0)
            mask = (np.abs(img - base) < 8).all(2)
            for t, b in runs(mask.mean(1) > 0.40, round(0.025 * H)):
                if not 0.13 * H < b - t < 0.76 * H:
                    continue
                spans = runs(mask[t:b].mean(0) > 0.32, round(0.003 * W))
                spans = [(l, r) for l, r in spans if 0.42 < (r - l) / (b - t) < 1.32]
                if len(spans) < 2:
                    continue
                mid = np.median([r - l for l, r in spans])
                group = [[l, t, r, b] for l, r in spans if abs(r - l - mid) < mid * 0.1]
                if len(group) >= 2:
                    rows.append(group)
        require(bool(rows), "no repeated card row, choose a settled frame or specify boxes")
        boxes = max(rows, key=len)
    require(len(boxes) >= 2, "at least two visible cards required")
    stats = []
    fills = []
    inks = []
    edges = []
    gaps = []
    for i, (l, t, r, b) in enumerate(boxes):
        require(0 <= l < r <= W and 0 <= t < b <= H, "sample box outside frame")
        w, h = r - l, b - t
        if i:
            gaps.append((l - boxes[i - 1][2]) / w)
        crop = img[t:b, l:r]
        base = np.median(crop.reshape(-1, 3), axis=0)
        fills.append(base)
        mask = np.abs(crop - base).max(2) > 90
        mask[: int(0.035 * h)] = False
        mask[-int(0.035 * h) :] = False
        mask[:, : int(w * 0.045)] = False
        mask[:, -int(w * 0.045) :] = False
        bands = runs(mask.mean(1) > 0.045, round(h * 0.022))
        bands = [(a, z) for a, z in bands if z - a >= h * 0.045]
        if len(bands) < 2:
            continue
        a, z = bands[0]
        j, k = bands[1]
        if not 0.16 <= (z - a) / h <= 0.42 or j / h < 0.5:
            continue
        inset = np.where(mask[a:z].any(0))[0][0] / w
        edge = img[t + int(h * 0.25) : t + int(h * 0.75), max(0, l - 3) : l + 5]
        edge_colors = np.median(edge, axis=0)
        edges.append(edge_colors[np.argmax(edge_colors.mean(1))])
        inks.append(np.median(crop[mask], axis=0))
        top_edge = np.where((np.abs(crop[:1] - base) < 7).all(2).any(0))[0]
        rad = (top_edge[0] / w + 0.035) if len(top_edge) else 0.105
        stats.append([w / h, inset, a / h, (z - a) / h, j / h, (k - j) / h, rad])
    require(len(stats) >= 2 and min(gaps) > 0, "not a separated numbered-card row")
    aspect, inset, top, height, lt, lh, radius = map(float, np.median(stats, axis=0))
    text = np.median(inks, axis=0)
    accent = text
    if focus is not None:
        # Measure a changed ink in the top region of the enlarged card, excluding scenery.
        base = np.median(fills, axis=0)
        mask = (np.abs(focus - base) < 10).all(2)
        spans = runs(mask.mean(0) > 0.22, round(W * 0.01))
        spans = [(l, r) for l, r in spans if r - l > W * 0.09]
        require(bool(spans), "no focus card found")
        l, r = max(spans, key=lambda lr: lr[1] - lr[0])
        ys = np.where(mask[:, l:r].mean(1) > 0.35)[0]
        require(len(ys) > 10, "no focus region")
        block = focus[ys[0] + 4 : ys[0] + int((ys[-1] - ys[0]) * 0.46), l + 4 : r - 4]
        samples = block[np.abs(block - base).max(2) > 100]
        require(len(samples) > 60, "missing focus ink")
        accent = np.median(samples, axis=0)
    return {
        "sample_boxes": boxes,
        "fill": hexc(np.median(fills, axis=0)),
        "text": hexc(text),
        "accent": hexc(accent),
        "stroke": hexc(np.median(edges, axis=0)),
        "aspect": round(aspect, 4),
        "gap": round(float(np.median(gaps)), 4),
        "radius": round(min(0.22, radius), 4),
        "inset": round(inset, 4),
        "number_top": round(top, 4),
        "number_height": round(height, 4),
        "label_top": round(lt, 4),
        "label_height": round(lh, 4),
    }


def extract(path, sample_ms, focus_ms=None):
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    values = measure(
        frame_rgb(path, sample_ms), frame_rgb(path, focus_ms) if focus_ms is not None else None
    )
    return Style(source_sha256=digest, sample_ms=sample_ms, focus_ms=focus_ms, **values)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clip", type=Path, required=True)
    parser.add_argument("--sample-ms", type=int, required=True)
    parser.add_argument("--focus-ms", type=int)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    style = extract(args.clip, args.sample_ms, args.focus_ms)
    with args.out.open("x", encoding="utf8") as f:
        f.write(style.model_dump_json(indent=2))
    print(style)
