"""Local review journal. A production claim never counts as a human vote."""

import json
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .store import digest, dump


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    review_id: str = Field(pattern="^[a-f0-9]{32}$")
    previous_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    group_id: str = Field(min_length=1, max_length=256)
    attempt_id: str = Field(min_length=1, max_length=256)
    shot_id: str = Field(min_length=1, max_length=256)
    use_id: str = Field(default="", max_length=128)
    adoption: Literal["unknown", "yes", "partial", "no"] = "unknown"
    verdict: Literal["like", "revise", "neutral"] = "neutral"
    note: str = Field(default="", max_length=1000)
    group_ms: list[int] | None = Field(default=None, min_length=2, max_length=2)


def bounds(inputs):
    shots = inputs["shots"]
    return shots[-1]["end_ms"] - shots[0]["start_ms"]


def valid_span(span, duration):
    return (isinstance(span, list) and len(span) == 2
            and all(type(v) is int for v in span)
            and 0 <= span[0] < span[1] <= duration)


def claims(inputs, report):
    known = {u["use_id"] for u in inputs.get("design_uses", [])}
    result = {}
    if not known or not isinstance(report, list):
        return result
    for entry in report:
        if not isinstance(entry, dict):
            continue
        key, state = entry.get("use_id"), entry.get("status")
        if not isinstance(key, str) or key not in known or key in result:
            continue
        if state not in ("used", "partial", "skipped"):
            continue
        span, reason = entry.get("group_ms"), entry.get("reason")
        result[key] = {"status": state, "reason": reason[:300] if isinstance(reason, str) else "",
                           "group_ms": span if state != "skipped" and valid_span(span, bounds(inputs)) else None}
    return result


def save_review(w, body):
    data = body.model_dump()
    stamp = digest(dump(data).encode())
    with w.store.tx() as c:
        old = c.execute("SELECT fingerprint,body FROM v41_reviews WHERE scope=? AND review_id=?",
                        (w.scope, body.review_id)).fetchone()
        if old:
            if old[0] != stamp:
                raise HTTPException(409, "重复请求内容不一致")
            return json.loads(old[1])
        group = w._load(c)["groups"].get(body.group_id, {})
        task, result = group.get("task") or {}, group.get("result") or {}
        if (group.get("status") != "completed" or result.get("attempt_id") != body.attempt_id
                or task.get("attempt_id") != body.attempt_id):
            raise HTTPException(409, "片段已更新，请刷新后核对新版")
        inputs = task["inputs"]
        if not any(s["shot_id"] == body.shot_id for s in inputs["shots"]):
            raise HTTPException(422, "分镜不属于本组")
        use = next((u for u in inputs.get("design_uses", [])
                    if u["use_id"] == body.use_id and u["shot_id"] == body.shot_id), None)
        if not use and (body.use_id or body.adoption != "unknown"):
            raise HTTPException(422, "本版没有这条借用计划")
        if body.group_ms is not None and not valid_span(body.group_ms, bounds(inputs)):
            raise HTTPException(422, "请在本组时长内标记起止时间")
        target = (w.scope, body.attempt_id, body.shot_id, body.use_id)
        prev = c.execute("SELECT review_id FROM v41_reviews WHERE scope=? AND attempt=? "
                         "AND shot=? AND use_id=? ORDER BY seq DESC LIMIT 1", target).fetchone()
        if (prev[0] if prev else None) != body.previous_id:
            raise HTTPException(409, "评价已更新，请刷新后核对")
        data.update(artifact_id=result["preview_artifact_id"], plan_revision=task["plan_revision_id"],
                    clip_ref=use["clip_ref"] if use else None, at=datetime.now(UTC).isoformat())
        c.execute("INSERT INTO v41_reviews(scope,attempt,shot,use_id,review_id,fingerprint,body) "
                  "VALUES(?,?,?,?,?,?,?)", (*target, body.review_id, stamp, dump(data)))
        return data


def latest(c, scope):
    return {(attempt, shot, use): json.loads(raw) for attempt, shot, use, raw in c.execute(
        "SELECT attempt,shot,use_id,body FROM v41_reviews WHERE scope=? AND seq IN "
        "(SELECT MAX(seq) FROM v41_reviews WHERE scope=? GROUP BY attempt,shot,use_id)",
        (scope, scope))}


def decorate_reviews(w, state, groups):
    with w.store.tx(False) as c:
        votes = latest(c, w.scope)
    for view in groups:
        group = state["groups"][view["group_id"]]
        if group["status"] != "completed":
            continue
        aid = group["result"]["attempt_id"]
        view["review_attempt"] = aid
        for shot in view["motion_shots"]:
            sid = shot["shot_id"]
            shot["review"] = votes.get((aid, sid, ""))
            shot["design_uses"] = [
                dict(u, claim=group.get("design_claims", {}).get(u["use_id"]),
                     review=votes.get((aid, sid, u["use_id"])))
                for u in shot["design_uses"]]


def summary(c, scope, state):
    votes = latest(c, scope) if c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v41_reviews'"
    ).fetchone() else {}
    shots = planned = claimed = confirmed = rejected = 0
    for group in state["groups"].values():
        if group["status"] != "completed":
            continue
        aid = group["result"]["attempt_id"]
        shots += sum((aid, sid, "") in votes for sid in group["shot_ids"])
        for use in group["task"]["inputs"].get("design_uses", []):
            planned += 1
            key = use["use_id"]
            status = group.get("design_claims", {}).get(key, {}).get("status")
            claimed += status in ("used", "partial")
            vote = votes.get((aid, use["shot_id"], key), {}).get("adoption")
            confirmed += vote in ("yes", "partial")
            rejected += vote == "no"
    return {"shots": shots, "planned": planned, "claimed": claimed, "confirmed": confirmed,
                "rejected": rejected, "unknown": planned-confirmed-rejected}
