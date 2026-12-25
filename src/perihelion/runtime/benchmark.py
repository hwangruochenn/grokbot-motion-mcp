"""Production evidence and human labels, isolated from workflow state and taste."""

import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import analytics, memory_feedback, reviews
from . import experiments as exp
from .store import dump

LABELS = {
    "creative": {"accept": "直接可用", "revise": "质量需改", "changed": "需求变化"},
    "retrieval": {"full": "完整适用", "partial": "局部适用", "no": "不适用"},
    **memory_feedback.LABELS,
    "memory_route": {"applicable": "应使用", "not_applicable": "应跳过"},
}
GRADES = {"full": 2, "partial": 1, "no": 0}


def ranking(pools):
    """Evaluate only fully judged top-k pools. Ideal ranking is pool-relative."""
    rr = []
    gains = []
    hits = []
    empty = 0
    for labels in pools:
        if not labels:
            empty += 1
            continue
        if any(v not in GRADES for v in labels):
            continue
        g = [GRADES[v] for v in labels]
        rr.append(next((1 / i for i, x in enumerate(g, 1) if x), 0))
        hits.append(int(any(g)))

        def dcg(values):
            return sum((2**v - 1) / math.log2(i + 2) for i, v in enumerate(values))

        ideal = dcg(sorted(g, reverse=True))
        if ideal:
            gains.append(dcg(g) / ideal)
    return {
        "total": len(pools),
        "judged": len(rr),
        "empty": empty,
        "hit": sum(hits),
        "mrr": round(sum(rr) / len(rr), 4) if rr else None,
        "ndcg": round(sum(gains) / len(gains), 4) if gains else None,
        "ndcg_n": len(gains),
    }


def capture(root):
    with analytics.snapshot(root) as (db, scope):
        state = json.loads(
            db.execute("SELECT data FROM v4_state WHERE scope=?", (scope,)).fetchone()[0]
        )
        events = [
            json.loads(raw)
            for (raw,) in db.execute(
                "SELECT body FROM v4_log WHERE scope=? AND json_extract(body,'$.type') IN ('retrieval','dispatched','production_result','submit_plan') ORDER BY seq",
                (scope,),
            )
        ]
        boards = {
            seq: json.loads(raw or "{}")
            for seq, raw in db.execute(
                "SELECT seq,json_extract(snapshot,'$.board') FROM v4_log WHERE scope=? AND json_extract(body,'$.type')='submit_plan'",
                (scope,),
            )
        }
        contexts = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='v41_memory_context'").fetchone():
            contexts = {
                ref: json.loads(raw)
                for ref, raw in db.execute(
                    "SELECT ref,body FROM v41_memory_context WHERE scope=?", (scope,)
                )
            }
        routes = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='v43_memory_routes'").fetchone():
            routes = [(ref, at, json.loads(raw)) for ref, at, raw in db.execute(
                "SELECT ref,at,body FROM v43_memory_routes WHERE scope=? ORDER BY at,ref", (scope,))]
        signals = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='v41_reviews'").fetchone():
            for v in reviews.latest(db, scope).values():
                signals.append(
                    {
                        "kind": "review",
                        "group": v["group_id"],
                        "shot": v["shot_id"],
                        "attempt": v["attempt_id"],
                        "span": v["group_ms"],
                        "verdict": v["verdict"],
                        "note": v["note"],
                        "id": v["review_id"],
                    }
                )
        last_success = {}
        for (raw,) in db.execute(
            "SELECT body FROM v4_log WHERE scope=? AND json_extract(body,'$.type') IN ('dispatched','production_result','edit','undo') ORDER BY seq",
            (scope,),
        ):
            ev = json.loads(raw)
            payload = ev["payload"]
            if ev["type"] == "edit":
                group = payload.get("group_id")
                signals.append(
                    {
                        "kind": "edit",
                        "group": group,
                        "seq": ev["seq"],
                        "note": payload.get("instruction", ""),
                        "attempt": last_success.get(group),
                    }
                )
            elif ev["type"] == "undo":
                signals.append(
                    {"kind": "undo", "seq": ev["seq"], "note": "撤销事件，需复核对应修改"}
                )
            elif ev["type"] == "dispatched":
                last_success[("attempt", payload["attempt_id"])] = payload["group_id"]
            elif payload.get("status") == "completed":
                attempt = payload["attempt_id"]
                last_success[last_success.get(("attempt", attempt))] = attempt
    rows = []
    queries = []
    sent = {}
    first = set()
    shots = {}
    pending = []

    def add(track, identity, **fields):
        item = memory_feedback.item_id(root.name, track, identity)
        rows.append(dict(item=item, track=track, **fields))
        return item

    for event in events:
        p = event["payload"]
        kind = event["type"]
        aid = p.get("attempt_id")
        if kind == "retrieval":
            pending.append((event["seq"], p))
        if kind == "submit_plan":
            shots = {s["shot_id"]: s for s in boards[event["seq"]].get("shots", [])}
            for seq, q in pending:
                sid = q["segment_id"]
                quotes = list(
                    dict.fromkeys(
                        a["quote"]
                        for s in shots.values()
                        if sid in s.get("segment_ids", [])
                        for a in s.get("anchors", [])
                        if a.get("quote")
                    )
                )
                ids = []
                for c in sorted(q.get("candidates", []), key=lambda c: c.get("rank", 999))[:3]:
                    url = (c.get("evidence") or {}).get("preview_url", "")
                    ids.append(
                        add(
                            "retrieval",
                            [seq, q["query_id"], c],
                            title=sid,
                            seq=seq,
                            text=" ".join(quotes),
                            actions=[a["action"] for a in c.get("actions", []) if "action" in a],
                            source=c.get("card_uid"),
                            preview=url if url.startswith("/media/videos/") else None,
                        )
                    )
                queries.append(
                    {
                        "seq": seq,
                        "segment": sid,
                        "query": q["query_id"],
                        "method": q.get("card_method"),
                        "index": q.get("index_version"),
                        "items": ids,
                    }
                )
            pending = []
        if kind == "dispatched":
            sent[aid] = (p["group_id"], shots, p.get("input_digest"))
        if kind != "production_result" or p.get("status") != "completed" or aid not in sent:
            continue
        group, board, inputs = sent[aid]
        media = {"attempt": aid, "sha": p["preview_artifact_id"]}
        if group not in first:
            first.add(group)
            add("creative", media, title=group, media=media, seq=event["seq"], inputs=inputs)
        ctx = contexts.get(aid, {})
        starts = [board[s]["start_ms"] for s in ctx if s in board]
        for sid, info in ctx.items():
            shot = board.get(sid)
            for track, rule in memory_feedback.candidates(info):
                span = (
                    [shot[k] - min(starts) for k in ("start_ms", "end_ms")]
                    if shot and starts
                    else None
                )
                add(
                    track,
                    [media, sid, rule],
                    title=group + " · " + sid,
                    media=media,
                    span=span,
                    seq=event["seq"],
                    rule=rule,
                    scenes=info.get("scenes", []),
                    focus_signal=info.get("focus_signal"),
                    inputs=inputs,
                )
    # Judge the applicability of the exact historical candidates independently of
    # the generated video. Deduplicate unchanged inputs across repeated attempts.
    route_batches = {}
    for ref, at, batch in routes:
        if batch.get("stage") != "shot" or batch.get("status") in ("pending", "inherited", "legacy_repair"):
            continue
        old = route_batches.get(batch["fingerprint"])
        if not old or (old[2]["status"] != "semantic" and batch["status"] == "semantic"):
            route_batches[batch["fingerprint"]] = (ref, at, batch)
    route_items = {}
    for ref, at, batch in route_batches.values():
        model_decisions = {
            (case["shot_id"], candidate["id"], candidate["version"], candidate["target"]):
                batch.get("decisions", {}).get(candidate["candidate_id"], {})
            for case in batch["request"]["cases"] for candidate in case["candidate_memories"]
        }
        for sid, info in batch["baseline"].items():
            actual = batch["actual"][sid]
            case_id = exp.hash_of([batch["schema"], batch["project"], batch["cases"][sid],
                                   info["scope_matches"], info["route_outcomes"]])
            before = {tuple(r["key"]): r for r in info["route_outcomes"]}
            after = {tuple(r["key"]): r for r in actual["route_outcomes"]}
            for rule in info["route_candidates"]:
                key = (rule["id"], rule["version"], rule["target"])
                item = memory_feedback.item_id(root.name, "memory_route", [case_id, key])
                vote = model_decisions.get((sid, *key), {})
                route_status = vote.get("source", batch["status"])
                old = route_items.get(item)
                if old and (old["route_status"] in ("semantic", "local") or route_status not in ("semantic", "local")):
                    continue
                route_items[item] = {
                    "item": item, "track": "memory_route", "title": f"{batch['group']} · {sid}",
                    "seq": 0, "rule": rule, "route_context": batch["cases"][sid]["context"],
                    "scenes": info["scenes"], "attempt": ref, "at": at,
                    "route_status": route_status, "route_batch": batch["fingerprint"],
                    "route_latency_ms": batch.get("latency_ms"),
                    "route_input_bytes": batch.get("input_bytes"),
                    "route_response_bytes": batch.get("response_bytes"),
                    "prediction": {
                        "legacy": before[key]["apply"], "semantic": after[key]["apply"],
                        "decision": after[key]["decision"], "reason": after[key]["reason"],
                        "model_reason": vote.get("reason"), "model_decision": vote.get("model_decision"),
                        "selected": any((r["id"], r["version"], r["target"]) == key for r in actual["effective"]),
                    },
                }
    rows.extend(route_items.values())
    return {
        "signals": signals,
        "job": root.name,
        "version": state["version"],
        "queries": queries,
        "rows": rows,
        "memory_route_snapshots": [{"ref": ref, "at": at, **batch} for ref, at, batch in routes],
        "groups": len(state["groups"]),
        "unbound": len(pending),
    }


def connect(root):
    db = exp.database(root)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS bench_labels(job TEXT,item TEXT,version INTEGER,body TEXT,
      PRIMARY KEY(job,item,version));
    CREATE TABLE IF NOT EXISTS bench_reports(id TEXT PRIMARY KEY,job TEXT,at TEXT,body TEXT);
    """)
    return db


def summarize(data):
    labels = {row["item"]: row.get("vote", {}).get("value") for row in data["rows"]}
    result = {}
    for track in LABELS:
        vals = [labels[r["item"]] for r in data["rows"] if r["track"] == track]
        result[track] = dict(
            total=len(vals), **Counter(x if x and x != "undo" else "pending" for x in vals)
        )
    result["ranking"] = ranking([[labels[item] for item in q["items"]] for q in data["queries"]])

    def share(track, yes, no):
        good = result[track].get(yes, 0)
        total = good + result[track].get(no, 0)
        return {"count": good, "eligible": total, "rate": round(good / total, 4) if total else None}

    result["rates"] = {
        "first_accept": share("creative", "accept", "revise"),
        "follow": share("memory", "follow", "miss"),
        "interference": share("memory", "interfere", "ignore"),
        "false_skip": share("memory_skip", "false_skip", "correct_skip"),
    }
    result["routing"] = routing_metrics(data["rows"], data.get("memory_route_snapshots", []))
    result["issues"] = dict(
        Counter(
            r["vote"]["issue"]
            for r in data["rows"]
            if r.get("vote", {}).get("issue") and r["vote"]["value"] != "undo"
        )
    )
    return result


def routing_metrics(rows, snapshots):
    routes = [row for row in rows if row["track"] == "memory_route"]
    judged = [row for row in routes if row.get("vote", {}).get("value") in LABELS["memory_route"]]
    paired = [row for row in judged if row["route_status"] in ("semantic", "local")]

    def ratio(n, d):
        return round(n / d, 4) if d else None

    def score(arm, samples=paired):
        tp = fp = tn = fn = 0
        for row in samples:
            expected = row["vote"]["value"] == "applicable"
            predicted = row["prediction"][arm]
            tp += expected and predicted
            fp += not expected and predicted
            tn += not expected and not predicted
            fn += expected and not predicted
        return {"tp": tp, "fp": fp, "tn": tn, "fn": fn,
                "accuracy": ratio(tp + tn, len(samples)), "precision": ratio(tp, tp + fp),
                "recall": ratio(tp, tp + fn), "f1": ratio(2 * tp, 2 * tp + fp + fn),
                "false_positive_rate": ratio(fp, fp + tn)}

    batches = [x for x in snapshots if x["stage"] == "shot"]
    calls = [x for x in batches if x.get("latency_ms") is not None]
    usage = [x.get("runtime", {}).get("usage", {}) for x in calls]
    tokens = [x["totalTokens"] for x in usage if type(x.get("totalTokens")) is int]
    token_breakdown = {key: sum(x[key] for x in usage if type(x.get(key)) is int)
                       for key in ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")
                       if any(type(x.get(key)) is int for x in usage)}
    return {"total": len(routes), "judged": len(judged), "paired": len(paired),
            "selection": {mode: score("selected", [r for r in judged if r["route_status"] == mode])
                          for mode in ("direct", "hybrid")},
            "local_cases": sum(x["route_status"] == "local" for x in routes),
            "semantic_cases": sum(x["route_status"] == "semantic" for x in routes),
            "fallback_cases": sum(x["route_status"] == "fallback" for x in routes),
            "uncertain": sum("uncertain" in (x["prediction"]["decision"], x["prediction"].get("model_decision")) for x in routes),
            "legacy": score("legacy"), "semantic": score("semantic"),
            "calls": len(calls), "mean_latency_ms": round(sum(x["latency_ms"] for x in calls) / len(calls)) if calls else None,
            "fallback_batches": sum(x["status"] == "fallback" for x in batches),
            "pending_batches": sum(x["status"] == "pending" for x in batches),
            "usage_reported_calls": len(tokens), "total_tokens": sum(tokens) if tokens else None,
            "token_breakdown": token_breakdown,
            "input_bytes": sum(x.get("input_bytes") or 0 for x in calls),
            "response_bytes": sum(x.get("response_bytes") or 0 for x in calls)}


def build(root, db):
    data = capture(root)
    votes = {
        k: json.loads(raw)
        for k, raw in db.execute(
            "SELECT item,body FROM bench_labels WHERE job=? ORDER BY version", (root.name,)
        )
    }
    data["dataset"] = exp.hash_of([data["queries"], data["rows"]])
    for row in data["rows"]:
        row["vote"] = votes.get(row["item"], {})
    data["metrics"] = summarize(data)
    return data


def owner_routing(root, db, current):
    """Combine independently labeled projects within the authenticated owner's store."""
    rows = list(current["rows"])
    snapshots = list(current["memory_route_snapshots"])
    projects = int(any(row["track"] == "memory_route" for row in rows))
    unavailable = 0
    for path in sorted(root.parent.glob("*/runtime.sqlite3")):
        if path.parent == root:
            continue
        try:
            other = analytics.project(root.parent, path.parent.name)
            data = build(other, db)
        except (HTTPException, OSError, sqlite3.Error, ValueError):
            unavailable += 1
            continue
        projects += int(any(row["track"] == "memory_route" for row in data["rows"]))
        rows.extend(data["rows"])
        snapshots.extend(data["memory_route_snapshots"])
    return dict(routing_metrics(rows, snapshots), projects=projects, unavailable_projects=unavailable)


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    item: str = Field(pattern="^[a-f0-9]{64}$")
    version: int = Field(ge=0)
    value: str
    note: str = Field(max_length=600, default="")
    issue: Literal["", "facts", "reading", "timing", "design", "reuse", "other"] = ""


def install(app, host, guard):
    base = "/v4/jobs/{key}/bench"

    def auth(request, key):
        guard(request)
        return analytics.project(host.owner(request), key)

    @app.get(base)
    def view(key: str, request: Request, all_routes: bool = False):
        root = auth(request, key)
        with closing(connect(root)) as db:
            data = build(root, db)
            if all_routes:
                data["owner_routing"] = owner_routing(root, db, data)
            history = [
                {"id": i, "at": t, "metrics": json.loads(m), "dataset": d}
                for i, t, m, d in db.execute(
                    "SELECT id,at,json_extract(body,'$.metrics'),json_extract(body,'$.dataset') FROM bench_reports WHERE job=? ORDER BY rowid DESC",
                    (key,),
                )
            ]
        # Do not reveal rank before judging. The evidence export includes the order.
        data.pop("queries")
        data.pop("memory_route_snapshots")
        for row in data["rows"]:
            if row["track"] == "memory_route" and row.get("vote", {}).get("value") not in LABELS["memory_route"]:
                row.pop("prediction", None)
        data["rows"].sort(key=lambda x: (x["seq"], x["item"]))
        from . import langfuse_export as lf
        return dict(data, labels=LABELS, history=history, langfuse=bool(lf.config()))

    @app.post(base + "/langfuse")
    def sync_langfuse(key: str, request: Request):
        from . import langfuse_export as lf
        root = auth(request, key)
        settings = lf.config()
        if not settings:
            raise HTTPException(409, "请检查 .env 中的 Langfuse 配置")
        log = lf.events(root)
        if not log:
            raise HTTPException(409, "暂无制作记录")
        with closing(connect(root)) as db:
            data = build(root, db)
        if lf.events(root)[-1]["seq"] != log[-1]["seq"]:
            raise HTTPException(409, "制作记录刚刚更新，请重试")
        trace, batch = lf.batch_for(key, log, data)
        try:
            lf.send(settings, batch)
        except Exception:  # noqa: BLE001 - redact transport errors
            raise HTTPException(502, "Langfuse 未确认全部记录，请检查地址、密钥和网络后重试") from None
        return {"trace":trace,"count":len(batch)}

    @app.get(base + "/media/{item}")
    def video(key: str, item: str, request: Request):
        root = auth(request, key)
        row = next((x for x in capture(root)["rows"] if x["item"] == item and x.get("media")), None)
        if not row:
            raise HTTPException(404)
        return FileResponse(exp.video_path(root, row["media"]), media_type="video/mp4")

    @app.post(base + "/label")
    def label(key: str, request: Request, body: Label):
        root = auth(request, key)
        row = next((r for r in capture(root)["rows"] if r["item"] == body.item), None)
        if not row or body.value not in {*LABELS[row["track"]], "unknown", "undo"}:
            raise HTTPException(422, "请核对案例和评价类型")
        if row.get("media") and body.value not in ("unknown", "undo"):
            exp.video_path(root, row["media"])
        with closing(connect(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute(
                "SELECT coalesce(max(version),0) FROM bench_labels WHERE job=? AND item=?",
                (key, body.item),
            ).fetchone()[0]
            if version != body.version or (not version and body.value == "undo"):
                raise HTTPException(409, "评价已更新，请刷新")
            vote = dict(body.model_dump(), at=exp.stamp(), version=version + 1)
            db.execute(
                "INSERT INTO bench_labels VALUES(?,?,?,?)",
                (key, body.item, version + 1, dump(vote)),
            )
        return vote

    @app.post(base + "/freeze")
    def freeze(key: str, request: Request):
        root = auth(request, key)
        with closing(connect(root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            data = build(root, db)
            data.update(
                schema="studio.benchmark.v1",
                grader=exp.hash_of(Path(__file__).read_text(encoding="utf8")),
                history=[
                    json.loads(x)
                    for (x,) in db.execute(
                        "SELECT body FROM bench_labels WHERE job=? ORDER BY rowid", (key,)
                    )
                ],
            )
            eid = exp.hash_of(data)
            db.execute(
                "INSERT OR IGNORE INTO bench_reports VALUES(?,?,?,?)",
                (eid, key, exp.stamp(), dump(data)),
            )
        return {"id": eid}

    @app.get(base + "/reports/{eid}")
    def report(key: str, eid: str, request: Request):
        root = auth(request, key)
        with closing(connect(root)) as db:
            row = db.execute(
                "SELECT body,at FROM bench_reports WHERE job=? AND id=?", (key, eid)
            ).fetchone()
        if not row:
            raise HTTPException(404)
        return dict(json.loads(row[0]), id=eid, at=row[1])
