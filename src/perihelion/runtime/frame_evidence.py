"""Detect large, uncropped, axis-aligned source images in sampled video frames."""

import re

import numpy as np
from PIL import Image

from . import assembly

WIDTH, HEIGHT, RATE = 160, 90, 4
THRESHOLD = 0.85


def references(root, case):
    folder = root / case["id"] / "scene" / "assets"
    if not re.fullmatch("[0-9a-f]{32}", case["id"]) or folder.resolve() != folder:
        return []
    return [
        p
        for p in sorted(folder.glob("*"))
        if p.is_file()
        and not p.is_symlink()
        and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        and re.fullmatch("[0-9a-f]{64}", p.stem)
        and p.stat().st_size < 32_000_000
    ][:4]


def matches(frames, image):
    # Valid windows of circular cross-correlation have no wrap-around.
    specs = []
    for w in range(96, WIDTH + 1, 4):
        h = round(w * image.height / image.width)
        if not 12 <= h <= HEIGHT:
            continue
        template = np.asarray(image.resize((w, h), Image.Resampling.LANCZOS), dtype=float)
        template -= template.mean()
        norm = np.sqrt((template**2).sum())
        if norm < 4 * np.sqrt(w * h):
            continue
        specs.append((w, h, np.fft.rfft2(template / norm, s=(HEIGHT, WIDTH), axes=(-2, -1)).conj()))
    if not specs:
        return None
    found = []
    for start in range(0, len(frames), 16):
        batch = frames[start : start + 16].astype(float)
        integral = np.pad(
            np.stack([batch, batch**2]).cumsum(-2).cumsum(-1), ((0, 0), (0, 0), (1, 0), (1, 0))
        )
        spectrum = np.fft.rfft2(batch)
        best = np.zeros(len(batch))
        widths = np.zeros(len(batch), dtype=int)
        for w, h, t in specs:
            sums, squares = (
                integral[:, :, h:, w:]
                - integral[:, :, h:, :-w]
                - integral[:, :, :-h, w:]
                + integral[:, :, :-h, :-w]
            )
            denom = np.sqrt(np.maximum(squares - sums**2 / (w * h), 16 * w * h))
            corr = np.fft.irfft2(spectrum * t)[:, : HEIGHT - h + 1, : WIDTH - w + 1]
            scores = (corr / denom).max(axis=(1, 2))
            widths[scores > best] = w
            best = np.maximum(best, scores)
        for i in np.flatnonzero(best >= THRESHOLD):
            found.append((int(start + i), int(widths[i]), float(best[i])))
    intervals = []
    for i, w, score in found:
        if not intervals or intervals[-1]["end_ms"] != i * 250:
            intervals.append({"start_ms": i * 250, "peak": 0, "width_pct": 0})
        row = intervals[-1]
        row["end_ms"] = (i + 1) * 250
        if score > row["peak"]:
            row.update(peak=round(score, 3), width_pct=round(w / WIDTH * 100, 1))
    return [x for x in intervals if x["end_ms"] - x["start_ms"] >= 500]


def inspect(raw, assets, expected):
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, HEIGHT, WIDTH)
    results = []
    for p in assets:
        entry = {"asset": p.stem, "intervals": None}
        results.append(entry)
        try:
            if assembly.sha(p) != expected.get(p.stem):
                continue
            with Image.open(p) as im:
                if im.width * im.height > 20_000_000:
                    continue
                entry["intervals"] = matches(frames, im.convert("L"))
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
    return results

