"""Periodically propose profile edits. Only reviewed changes enter the rule history."""

import json
import logging
import sqlite3
from contextlib import closing
from threading import Thread
from time import time
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..observability.v4 import clean
from . import memory
from .store import dump, uid

log = logging.getLogger(__name__)


class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    merge_ids: list[str] = Field(default_factory=list, max_length=11)
    tier: memory.Tier
    problem: str = Field(max_length=240)
    condition: str = Field(max_length=240)
    desired: str = Field(min_length=1, max_length=500)
    exception: str = Field(max_length=240)
    reason: str = Field(min_length=1, max_length=400)


class Batch(BaseModel):
    items: list[Suggestion] = Field(max_length=8)


class Action(BaseModel):
    op: Literal["run", "accept", "dismiss"]
    run: str = ""
    key: str = ""


def connect(owner):
    db = sqlite3.connect(owner / "learning.db", timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS memory_sweeps(
        project TEXT PRIMARY KEY, run TEXT, watermark INTEGER, stamp REAL, state TEXT, body TEXT)""")
    return db


def panel(w):
    with closing(connect(w.store.root.parent)) as db:
        row = db.execute(
            "SELECT run,stamp,state,body FROM memory_sweeps WHERE project=?",
            (w.snapshot()["project_id"],),
        ).fetchone()
    if not row:
        return {"state": "idle", "items": []}
    run, stamp, state, body = row
    if state == "running" and stamp < time() - 300:
        state = "failed"
    return {"run": run, "state": state, "items": json.loads(body)}


def build(result, rules):
    seen = set()
    items = []
    for s in Batch.model_validate(result).items:
        ids = [s.id, *s.merge_ids]
        if len(set(ids)) != len(ids) or seen.intersection(ids) or not set(ids) <= rules.keys():
            raise ValueError("invalid merge ids")
        seen.update(ids)
        sources = [rules[k] for k in ids]
        if (
            len(
                {
                    (r["scope"], r["selector"], r["target"], r.get("routing", "scope"))
                    for r in sources
                }
            )
            != 1
        ):
            raise ValueError("incompatible rules")
        if not s.desired.strip() or clean(dump(s.model_dump())) != dump(s.model_dump()):
            raise ValueError("invalid text")
        main = sources[0]
        if len(sources) > 1 and any(
            (r["condition"], r["exception"]) != (main["condition"], main["exception"])
            for r in sources[1:]
        ):
            continue
        fields = s.model_dump(exclude={"id", "merge_ids", "reason"})
        if len(ids) == 1 and all(main.get(k, "") == v for k, v in fields.items()):
            continue
        refs = list(dict.fromkeys(e["id"] for r in sources for e in r["evidence"]))
        if len(refs) > 12:
            continue
        cmd = memory.Decision(
            op="confirm",
            id=s.id,
            version=main["version"],
            kind=main.get("kind"),
            scope=main["scope"],
            scene=main["selector"] if main["scope"] == "scene" else "",
            target=main["target"],
            routing=main.get("routing", "scope"),
            evidence_ids=refs,
            topics=sorted({t for r in sources for t in r.get("topics", [])}),
            **fields,
        )
        items.append(
            {
                "key": uid(),
                "cmd": cmd.model_dump(),
                "reason": s.reason,
                "pause": {r["id"]: r["version"] for r in sources[1:]},
            }
        )
    return items


def process(w, project, run, rules, used):
    from .studio_engine import ask

    state, items = "failed", []
    try:
        fields = (
            "id",
            "scope",
            "selector",
            "target",
            "topics",
            "tier",
            "problem",
            "condition",
            "desired",
            "exception",
        )
        context = {
            "core_limit": get_settings().memory_core_chars,
            "core_used": used,
            "rules": [
                dict(
                    {k: r.get(k, "") for k in fields},
                    evidence_count=len({e.get("source") for e in r["evidence"]}),
                )
                for r in rules.values()
            ],
        }
        if clean(dump(context)) != dump(context):
            raise ValueError("sensitive text")
        result = ask(w, w.store.root / "memory-consolidate" / run, "memory_consolidate", context)
        items = build(result, rules)
        state = "ready" if items else "done"
    except Exception:  # noqa: BLE001 - preserve production tasks on a failed sweep
        log.warning("Memory consolidation failed for run %s", run)
    with closing(connect(w.store.root.parent)) as db, db:
        db.execute(
            "UPDATE memory_sweeps SET state=?,body=? WHERE project=? AND run=?",
            (state, dump(items), project, run),
        )


def start(w, manual=False):
    interval = get_settings().memory_consolidate_every
    if not manual and not interval:
        return
    project = w.snapshot()["project_id"]
    run = uid()
    with closing(connect(w.store.root.parent)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        last = db.execute(
            "SELECT watermark,state,stamp FROM memory_sweeps WHERE project=?", (project,)
        ).fetchone()
        if last and (last[1] == "ready" or (last[1] == "running" and last[2] > time() - 300)):
            if manual:
                raise HTTPException(409, "已有整理任务或待确认的建议")
            return
        latest = memory.latest_rows(db)
        used = memory.assign_tiers(latest.values())
        visible = {
            k: r
            for k, r in latest.items()
            if r["status"] == "active" and (r["scope"] != "project" or r["selector"] == project)
        }
        if not visible:
            if manual:
                raise HTTPException(409, "暂无已启用偏好")
            return
        count = db.execute(
            """SELECT count(*) FROM v41_suggestions
            WHERE json_extract(body,'$.status')='active' AND
            (json_extract(body,'$.scope')!='project' OR json_extract(body,'$.selector')=?)""",
            (project,),
        ).fetchone()[0]
        if not manual and count - (last[0] if last else 0) < interval:
            return
        # Rotate archived rules in bounded groups so the sweep itself stays small.
        archived = sorted(
            (r for r in visible.values() if r["tier"] == "archive"),
            key=lambda r: (r["scope"], r["selector"], r["target"], r["condition"], r["id"]),
        )
        window = 32
        if len(archived) > window:
            offset = (count // max(interval, 1) * window) % len(archived)
            selected = {r["id"] for r in (archived[offset:] + archived[:offset])[:window]}
            visible = {k: r for k, r in visible.items() if r["tier"] == "core" or k in selected}
        db.execute(
            "INSERT OR REPLACE INTO memory_sweeps VALUES(?,?,?,?,'running','[]')",
            (project, run, count, time()),
        )
    Thread(target=process, args=(w, project, run, visible, used), daemon=True).start()


def schedule(w):
    try:
        start(w)
    except Exception:
        log.exception("Could not schedule memory consolidation")


def act(w, action):
    if action.op == "run":
        start(w, manual=True)
        return
    project = w.snapshot()["project_id"]
    owner = w.store.root.parent
    pool = memory.evidence(owner) if action.op == "accept" else {}
    with closing(connect(owner)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT body FROM memory_sweeps WHERE project=? AND run=? AND state='ready'",
            (project, action.run),
        ).fetchone()
        items = json.loads(row[0]) if row else []
        item = next((i for i in items if i["key"] == action.key), None)
        if not item:
            raise HTTPException(409, "建议已变化，请刷新")
        if action.op == "accept":
            for key, version in item["pause"].items():
                memory.commit_decision(
                    db, project, memory.Decision(op="pause", id=key, version=version), pool
                )
            memory.commit_decision(db, project, memory.Decision.model_validate(item["cmd"]), pool)
        items.remove(item)
        db.execute(
            "UPDATE memory_sweeps SET state=?,body=? WHERE project=?",
            ("ready" if items else "done", dump(items), project),
        )


def install(app, host, guard):
    @app.post("/v4/jobs/{key}/memory/consolidate")
    def update(key: str, request: Request, body: Action):
        guard(request)
        act(host._authorized(key, request), body)
        return {"ok": True}
