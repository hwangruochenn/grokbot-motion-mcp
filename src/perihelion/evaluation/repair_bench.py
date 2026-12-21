import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from ..runtime import context_budget, repair
from .metrics import DOCS, metric


def run():
    cases = [json.loads(x) for x in (DOCS / "repair_bench.jsonl").read_text("utf8").splitlines()]
    rows = []
    bad = blocked = calls = success = full = small = unknown = 0
    skills = DOCS.parents[1] / "skills"
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for c in cases:
            scene = c["scene"]
            shots = [
                {
                    "start_ms": 0,
                    "end_ms": 4000,
                    "actions": [{"action": "按口播展示百分比并保留来源"}],
                }
            ]
            task = SimpleNamespace(attempt_id=c["id"], inputs={"shots": shots})
            folder = root / task.attempt_id
            folder.mkdir()
            (folder / "render.log").write_text(c["log"])
            d = repair.diagnose(root, task, c["reason"], scene, "fixture")
            d = repair.bounded(d, c.get("repair_used", False), False)
            action = d["action"]
            ok = [d["code"], action] == c["expected"]
            passed = False
            requests = []

            def recorded(request, requests=requests, patch=c["patch"]):
                requests.append(request)
                return patch

            try:
                repair.attempt(scene, d, c["seconds"], recorded)
                passed = True
                success += 1
            except repair.RepairStopped:
                pass
            invoked = bool(requests)
            if d["confidence"] == "unavailable":
                unknown += 1
            if invoked and not c["patch"]:
                calls += 1
            if c["patch"] and d["confidence"] != "unavailable":
                args = {"scene": scene, "code": d["code"], "limit": 4}
                for attack in [
                    {"before": scene["js"], "after": "alert(42)"},
                    dict(c["patch"], src="bad"),
                    dict(c["patch"], after="0;fetch(1)"),
                ]:
                    bad += 1
                    try:
                        repair.apply_patch(scene["js"], attack, d["line"], **args)
                    except repair.RepairStopped:
                        blocked += 1
                if invoked:
                    request = requests[0]
                    baseline = {"task": task.inputs, "previous": scene}

                    def size(role, data):
                        return context_budget.pack(
                            (skills / role / "SKILL.md").read_text("utf8"), data
                        )[1]["context_bytes"]

                    full += size("producer", baseline)
                    small += size("repair", request)

            rows.append(
                {
                    "id": c["id"],
                    "slice": c["slice"],
                    "code": d["code"],
                    "action": action,
                    "correct": ok,
                    "available": d["confidence"] != "unavailable",
                    "invoked": invoked,
                    "patched": passed,
                }
            )
    n = len(rows)
    fixes = sum(bool(c["patch"]) for c in cases)
    missing = 3 * fixes - bad
    return {
        "rows": rows,
        "metrics": {
            "routing": metric(sum(x["correct"] for x in rows if x["available"]), n - unknown, n),
            "rejection": metric(blocked, bad, bad + missing),
            "false_invocation": metric(calls, n - fixes, n - fixes),
            "one_pass": metric(success, fixes - missing // 3, fixes),
            "bytes_saved": metric(full - small, full, full),
        },
    }
