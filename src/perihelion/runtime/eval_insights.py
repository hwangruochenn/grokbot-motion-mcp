"""Read-only assessment of recorded workflows and offline context variants."""
import json
from contextlib import closing

from fastapi import Request

from . import analytics, experiments, memory, taste


def trace(root):
    with analytics.snapshot(root) as (db, scope):
        events = [json.loads(r[0]) for r in db.execute(
            "SELECT body FROM v4_log WHERE scope=? ORDER BY seq", (scope,))]
        state = json.loads(db.execute("SELECT data FROM v4_state WHERE scope=?", (scope,)).fetchone()[0])
    sent, results, issues, repairs = {}, {}, [], []
    approved = False
    for event in events:
        kind, p = event["type"], event["payload"]
        aid = p.get("attempt_id")
        if kind == "submit_plan":
            approved = False
        elif kind == "approve_plan":
            approved = True
        elif kind == "dispatched":
            if not approved:
                issues.append(f"事件 {event['seq']} · 派发前未见方案确认")
            if aid in sent:
                issues.append(f"事件 {event['seq']} · 重复派发同一次尝试")
            sent[aid] = p["group_id"]
            if p.get("repair"):
                repairs.append((aid, p["repair"]))
        elif kind == "production_result":
            if aid not in sent or aid in results:
                issues.append(f"事件 {event['seq']} · 结果缺少对应派发或重复返回")
            results[aid] = p["status"]
        elif kind == "submit_cut":
            for a in p.get("group_versions", []):
                if results.get(a) != "completed":
                    issues.append(f"事件 {event['seq']} · 合成引用未完成版本")
    rows = [{"group": sent[a], "status": results.get(a,"unknown"), "automatic": bool(r.get("automatic")),
                 "source": r.get("attempt_id")} for a,r in repairs]
    return {"events": len(events), "dispatched": len(sent), "pending": len(sent.keys()-results.keys()),
                "issues": issues, "repairs": rows, "completed": sum(x["status"]=="completed" for x in rows),
                "groups": len(state["groups"]), "ready": sum(g["status"]=="completed" for g in state["groups"].values()),
                "cut": bool(state.get("cut")), "approved": bool(state.get("cut") and state.get("approved_cut"))}


def compare(root):
    from ..observability import Ledger
    from ..preferences import Preferences
    ledger = root.parent / "observability.db"
    rules = memory.catalog(root.parent, Preferences(Ledger(ledger)) if ledger.is_file() else None)
    cases, _ = experiments.retrieval(root.parent)
    rows = []
    for case in cases:
        text = case["input"]["narration"] + " " + case["input"]["instruction"]
        tags = memory.scene_tags({"text": text, "frame": {}})
        clips = [dict(case["candidates"][k], clip_id=k) for k in case["ranks"][1]]
        signal = memory.focus_signal(case["input"]["instruction"], bool(case["input"].get("materials")))
        variants = []
        for entries, picks in (([], []), (rules, []), (rules, clips)):
            out = memory.resolve_context(entries, root.name, scenes=tags, text=text,
                                         cards=[x["source"] for x in picks],
                                         clips=[x["clip_id"] for x in picks], signal=signal)
            variants.append({"rules": [r["desired"] for r in out["effective"]],
                                 "conflicts": len(out["conflicts"]), "clips": [x["note"] for x in picks]})
        rows.append({"id": case["id"], "text": text, "variants": variants})
    return rows


def install(app, host, guard):
    base = "/v4/jobs/{key}"

    @app.get(base + "/evaluation-insights")
    def insights(key: str, request: Request):
        guard(request)
        root = analytics.project(host.owner(request), key)
        return {"trace": trace(root), "cases": compare(root)}

    @app.get(base + "/experiments/{eid}/previews")
    def previews(key: str, eid: str, request: Request):
        guard(request)
        root = analytics.project(host.owner(request), key)
        with closing(experiments.database(root)) as db:
            run, _ = experiments.load(db, root, eid)
        refs = {case["candidates"][k]["source"] for _,case,k in experiments.items(run) if k}
        return {a["id"]: {"url": a["preview"], "poster": a["poster"]} for a in taste.sources(root.parent)
                if a["id"] in refs}
