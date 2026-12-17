"""Frozen historical rankings, not a new inference run."""

import csv
import json
from pathlib import Path

from . import digest, encode


def replay(path, root):
    data = json.loads(Path(path).read_bytes())
    folder = Path(root) / digest(data)
    folder.mkdir(exist_ok=True, parents=True)
    frozen = folder / "dataset.json"
    if not frozen.exists():
        with frozen.open("x", encoding="utf8") as f:
            f.write(encode(data))
    if digest(json.loads(frozen.read_bytes())) != folder.name:
        raise ValueError("modified dataset")
    cases = []
    for q in data["queries"]:
        candidates = sorted(
            (c for c in q["candidates"] if c["rank_after_retirement"]),
            key=lambda c: c["rank_after_retirement"],
        )
        case = {"id": q["query_id"], "review": q["human_outcome"]}
        for k in (1, 3, 5, 10):
            labels = [c["judgment"] for c in candidates[:k]]
            value = None
            if case["review"] != "unreviewed":
                if any(x in ("adapt", "partial_adapt") for x in labels):
                    value = 1
                elif len(labels) == k and all(
                    x in ("rejected", "no_full_adaptation") for x in labels
                ):
                    value = 0
            case[f"hit@{k}"] = value
        cases.append(case)
    report = {"experiment": folder.name, "mode": "historical", "samples": len(cases), "metrics": {}}
    for k in (1, 3, 5, 10):
        name = f"hit@{k}"
        known = [c[name] for c in cases if c[name] is not None]
        report["metrics"][name] = {
            "hits": sum(known),
            "judged": len(known),
            "unknown": len(cases) - len(known),
            "rate": sum(known) / len(known) if known else None,
        }
    for name, body in (("report", report), ("failures", [c for c in cases if c["hit@1"] == 0])):
        (folder / f"{name}.json").write_text(encode(body), encoding="utf8")
    with (folder / "cases.csv").open("w", newline="", encoding="utf8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "review", *report["metrics"]])
        writer.writeheader()
        writer.writerows(cases)
    return report
