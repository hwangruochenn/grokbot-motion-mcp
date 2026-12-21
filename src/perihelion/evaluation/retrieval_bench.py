"""Pool-relative ablation over anonymized, frozen rankings."""

import json
import math
from collections import Counter, defaultdict
from time import perf_counter_ns

from .metrics import DOCS, metric

GRADES = {
    "adapt": 2,
    "partial_adapt": 1,
    "rejected": 0,
    "no_full_adaptation": 0,
    "style_only": 0,
    "presenter_overlay": 0,
}


def fuse(channels, k=60, weights=(1, 1)):
    scores = Counter()
    for channel, weight in zip(channels, weights, strict=True):
        for i, item in enumerate(channel, 1):
            scores[item] += weight / (k + i)
    return sorted(scores, key=lambda item: (-scores[item], item))


def rerank(pool, ranking):
    if ranking is None or sorted(pool) != sorted(ranking):
        return pool
    return ranking


def score(order, labels):
    grades = [GRADES.get(x) for x in labels]
    top = [grades[i] for i in order[:3]]

    def dcg(values):
        return sum((2**v - 1) / math.log2(i + 2) for i, v in enumerate(values))

    hit1 = None if top and top[0] is None else int(bool(top and top[0]))
    hit3 = rr = ndcg = None
    if None not in top:
        hit3 = int(any(top))
        rr = next((1 / i for i, x in enumerate(top, 1) if x), 0)
    if None not in grades and any(grades):
        ndcg = dcg(top) / dcg(sorted(grades, reverse=True)[:3])
    return {"Hit@1": hit1, "Hit@3": hit3, "MRR@3": rr, "Pool-NDCG@3": ndcg}


def run():
    cases = json.loads((DOCS / "retrieval_frozen.json").read_bytes())
    rows = []
    for q in cases:
        pool = list(range(len(q["labels"])))
        channels = [pool, q["asr"]]
        if sorted(q["asr"]) != pool or sorted(q["qwen"]) != pool:
            raise ValueError("candidate mismatch")
        methods = {
            "cosine": lambda pool=pool: list(pool),
            "asr": lambda q=q: list(q["asr"]),
            "rrf10": lambda channels=channels: fuse(channels, 10),
            "rrf60": lambda channels=channels: fuse(channels),
            "weighted": lambda channels=channels: fuse(channels, 60, (2, 1)),
            "qwen3": lambda pool=pool, q=q: rerank(pool, q["qwen"]),
            "fallback": lambda pool=pool: rerank(pool, None),
        }
        for method, rank in methods.items():
            start = perf_counter_ns()
            order = rank()
            elapsed = (perf_counter_ns() - start) / 1e6
            labels = q["labels"] if q["reviewed"] else ["unjudged"] * len(pool)
            rows.append(
                {
                    "id": q["id"],
                    "slice": q["slice"],
                    "method": method,
                    "ms": elapsed,
                    "order": order,
                    "metrics": score(order, labels),
                }
            )
    baseline = {x["id"]: x for x in rows if x["method"] == "cosine"}
    result = {}
    for name in dict.fromkeys(x["method"] for x in rows):
        subset = [x for x in rows if x["method"] == name]
        n = len(subset)
        stats = {}
        for key in subset[0]["metrics"]:
            values = [x["metrics"][key] for x in subset if x["metrics"][key] is not None]
            stats[key] = metric(sum(values), len(values), n)
        stats["local_ms"] = metric(sum(x["ms"] for x in subset), n, n)
        stats["empty"] = metric(sum(not x["order"] for x in subset), n, n)
        slices = defaultdict(lambda: Counter(win=0, tie=0, loss=0, unknown=0))
        for row in subset:
            prev = baseline[row["id"]]
            a, b = (r["metrics"]["MRR@3"] for r in (prev, row))
            outcome = (
                "unknown" if None in (a, b) else "win" if b > a else "loss" if b < a else "tie"
            )
            slices[row["slice"]][outcome] += 1
            row["paired"] = outcome
            if outcome == "loss" or b == 0:
                row["cause"] = "positive_demoted" if outcome == "loss" else "no_positive_top3"
        result[name] = {"metrics": stats, "slices": slices}
    return {"rows": rows, "methods": result}
