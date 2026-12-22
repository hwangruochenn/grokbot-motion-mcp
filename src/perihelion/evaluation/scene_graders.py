"""Independent facts + measured pixels. Samples describe half-open stable intervals."""

from functools import wraps
from math import isfinite

from .metrics import metric


def conservative(fn):
    @wraps(fn)
    def check(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return "unknown"

    return check


def number(x):
    if type(x) not in (float, int) or not isfinite(x):
        raise ValueError
    return x


@conservative
def grade_axis_mapping(facts, frames, *, tolerance=2):
    """Points map id to [value, unit]. Frames map id to length or axis pixel coordinate."""
    if facts.get("scale") != "linear" or number(tolerance) < 0:
        return "unknown"
    points = facts["points"]
    mode = facts["binding"]
    if mode not in ("length", "axis") or not points:
        return "unknown"
    samples = [f["pixels"] for f in frames if f["stable"] is True]
    if not samples:
        return "unknown"
    units = {u for v, u in points.values()}
    if not all(units):
        return "unknown"
    if len(units) > 1 and not facts.get("conversion"):
        return "fail"
    factors = facts.get("conversion", dict.fromkeys(units, 1))
    if any(number(factors[u]) <= 0 for u in units):
        return "unknown"
    values = {k: number(v) * factors[u] for k, (v, u) in points.items()}
    if mode == "axis":
        anchors = sorted((number(v), number(y)) for v, y in facts["anchors"])
        if len(anchors) < 2:
            return "unknown"
        a, b = anchors[0]
        c, d = anchors[-1]
        slope = (d - b) / (c - a)
        if not slope or any(abs(b + (v - a) * slope - y) > tolerance for v, y in anchors):
            return "unknown"
    elif len(values) < 2 or max(values.values()) == 0 or min(values.values()) < 0:
        return "unknown"
    for sample in samples:
        pixels = {k: number(sample[k]) for k in values}
        if mode == "axis":
            if any(abs(b + (v - a) * slope - pixels[k]) > tolerance for k, v in values.items()):
                return "fail"
        else:
            # All lengths must admit the same positive px/unit within measurement error.
            if not any(pixels.values()) or any(
                values[i] < values[j] and pixels[i] > pixels[j] + tolerance
                for i in values
                for j in values
            ):
                return "fail"
            lo, hi = 0, float("inf")
            for k, v in values.items():
                y = pixels[k]
                if y < 0 or (not v and y > tolerance):
                    return "fail"
                if v:
                    lo = max(lo, (y - tolerance) / v)
                    hi = min(hi, (y + tolerance) / v)
            if lo > hi or hi <= 0:
                return "fail"
    return "pass"


def box(item):
    x, y, w, h = map(number, item["rect"])
    if min(w, h) < 0:
        raise ValueError
    return x, y, x + w, y + h


def intersect(a, b):
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def area(bounds):
    x, y, r, b = bounds
    return max(0, r - x) * max(0, b - y)


@conservative
def grade_evidence_window(
    window,
    target,
    samples,
    *,
    canvas=(100, 100),
    ambient=False,
    explicit_no_zoom=False,
    min_area=0.2,
    hold_ms=1000,
):
    """Rectangles are xywh. Missing time coverage cannot prove a short hold."""
    if ambient and not explicit_no_zoom:
        return "not_applicable"
    start, end = map(number, window)
    w, h = map(number, canvas)
    if end <= start or min(w, h, number(hold_ms)) <= 0 or not 0 < number(min_area) <= 1:
        return "unknown"
    last = start
    run = best = 0
    previous = None
    gap = False
    for frame in samples:
        t = max(start, number(frame["start"]))
        stop = min(end, number(frame["end"]))
        if stop <= t:
            continue
        if t < last:
            return "unknown"
        if t > last:
            gap = True
            run = 0
        last = stop
        items = frame["items"]
        obj = items.get(target)
        if not obj:
            run = 0
            continue
        if explicit_no_zoom and (abs(number(obj["scale"]) - 1) > 0.001 or obj.get("crop")):
            return "fail"
        rect = box(obj)
        visible = intersect(rect, (0, 0, w, h))
        blocked = any(
            other["layer"] == obj["layer"]
            and number(other["z"]) > number(obj["z"])
            and number(other["opacity"]) >= 0.99
            and area(intersect(visible, box(other))) > 0
            for key, other in items.items()
            if key != target
        )
        valid = (
            not blocked
            and number(obj["opacity"]) >= 0.9
            and area(visible) >= min_area * w * h
            and frame["stable"]
        )
        if previous != rect:
            run = 0
        previous = rect
        run = run + stop - t if valid else 0
        best = max(best, run)
    if (gap or last < end) and (best < hold_ms or explicit_no_zoom):
        return "unknown"
    if ambient:
        return "not_applicable"
    return "pass" if best >= hold_ms else "fail"


def fixtures():
    bars = {"scale": "linear", "binding": "length", "points": {"a": [2, "s"], "b": [3, "s"]}}
    axis = dict(bars, binding="axis", anchors=[[0, 100], [5, 0]])
    mixed = dict(bars, points={"a": [2, "s"], "b": [3, "min"]})
    for name, f, a, b, label in [
        ("bars", bars, 20, 30, "pass"),
        ("rescale", bars, 40, 60, "pass"),
        ("noise", bars, 20, 32, "pass"),
        ("reverse", bars, 30, 20, "fail"),
        ("ratio", bars, 20, 50, "fail"),
        ("units", mixed, 20, 30, "fail"),
        ("converted", dict(mixed, conversion={"s": 1, "min": 60}), 2, 180, "pass"),
        ("vertical", axis, 60, 40, "pass"),
        ("offset", axis, 65, 45, "fail"),
        ("log", dict(axis, scale="log"), 60, 40, "unknown"),
        ("unbound", dict(axis, anchors=[]), 60, 40, "unknown"),
    ]:
        yield name, label, grade_axis_mapping(f, [{"stable": True, "pixels": {"a": a, "b": b}}])
    obj = {"rect": [0, 0, 80, 60], "opacity": 1, "z": 1, "layer": "main", "scale": 1}

    def sample(start=0, end=2000, cover=None, stable=True, **changes):
        items = {"proof": dict(obj, **changes)}
        if cover:
            items["overlay"] = dict(obj, **cover)
        return {"start": start, "end": end, "stable": stable, "items": items}

    for name, frames, options, label in [
        ("highlight", [sample()], {"explicit_no_zoom": True}, "pass"),
        (
            "overview_zoom",
            [sample(end=500, rect=[0, 0, 10, 10]), sample(start=500, scale=2)],
            {},
            "pass",
        ),
        ("boundary", [sample(end=1000), sample(start=1000, opacity=0)], {}, "pass"),
        ("short", [sample(end=999), sample(start=999, opacity=0)], {}, "fail"),
        ("tiny", [sample(rect=[0, 0, 10, 10])], {}, "fail"),
        ("offscreen", [sample(rect=[95, 0, 80, 60])], {}, "fail"),
        ("moving", [sample(stable=False)], {}, "fail"),
        ("blocked", [sample(cover={"z": 2})], {}, "fail"),
        ("behind", [sample(cover={"z": 0})], {}, "pass"),
        ("transparent", [sample(cover={"z": 3, "opacity": 0})], {}, "pass"),
        ("ban", [sample(scale=1.2)], {"explicit_no_zoom": True}, "fail"),
        ("credit", [], {"ambient": True}, "not_applicable"),
        ("missing", [], {}, "unknown"),
    ]:
        yield name, label, grade_evidence_window((0, 2000), "proof", frames, **options)


def run():
    rows = [{"id": k, "expected": y, "actual": x} for k, y, x in fixtures()]

    def count(y, x):
        return sum(r["expected"] == y and r["actual"] == x for r in rows)

    tp, fp, fn, tn = [count(y, x) for x in ("fail", "pass") for y in ("fail", "pass")]
    n = sum(r["expected"] != "not_applicable" for r in rows)
    metrics = {k: metric(v, 1, 1) for k, v in {"TP": tp, "FP": fp, "FN": fn, "TN": tn}.items()}
    metrics.update(
        Precision=metric(tp, tp + fp, tp + fp),
        Recall=metric(tp, tp + fn, tp + fn),
        Abstention=metric(sum(r["actual"] == "unknown" for r in rows), n, n),
    )
    return {"rows": rows, "metrics": metrics}
