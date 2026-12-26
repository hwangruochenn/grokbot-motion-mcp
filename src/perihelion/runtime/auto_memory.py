"""Review-driven suggestions. Only the owner can commit changes to active rules."""

import json
import logging
import sqlite3
import threading
from contextlib import closing
from time import time
from typing import Literal, get_args

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..observability.v4 import clean
from . import memory, reviews
from .contracts import MemoryTopic
from .store import dump, uid

log = logging.getLogger(__name__)
lock = threading.Lock()
running = set()


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    kind: memory.MemoryKind
    quote: str = Field(min_length=1, max_length=500)
    fact: str = Field(min_length=1, max_length=1000)
    intent: Literal["remember", "forget"]


class Extraction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    items: list[Fact] = Field(max_length=4)
    skip_reason: str = Field(default="", max_length=400)


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tier: memory.Tier | None = None
    kind: memory.MemoryKind
    quote: str = Field(min_length=1, max_length=500)
    op: Literal["ADD", "UPDATE", "MERGE", "DEPRECATE"]
    id: str = ""
    scope: Literal["global", "project"] = "project"
    topics: list[MemoryTopic] = Field(default_factory=list, max_length=12)
    target: str = "motion"
    problem: str = ""
    condition: str = ""
    desired: str = ""
    exception: str = ""
    reason: str = Field(min_length=1, max_length=400)


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    skip_reason: str = Field(default="", max_length=400)
    items: list[Item] = Field(max_length=4)


def connect(owner):
    db = sqlite3.connect(owner / "learning.db", timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS auto_jobs(
        job TEXT, source TEXT, state TEXT, stamp REAL, body TEXT,
        PRIMARY KEY(job,source))""")
    db.execute("""CREATE TABLE IF NOT EXISTS auto_explicit(
        source TEXT PRIMARY KEY, job TEXT, note TEXT, scope TEXT)""")
    return db


def collect(w, source):
    owner, job = w.store.root.parent, w.store.root.name
    pool = memory.evidence(owner)
    current = pool.get(source)
    if not current or current.get("workflow") != job:
        raise HTTPException(409, "反馈已变更")
    context = {"feedback": current["note"], "verdict": current.get("verdict", current["kind"])}
    context["direct"] = "requested_scope" in current
    if context["direct"]:
        context["requested_scope"] = current["requested_scope"]
    refs = [source]
    if current.get("event"):
        with w.store.tx(False) as db:
            row = db.execute(
                "SELECT snapshot FROM v4_log WHERE scope=? AND json_extract(body,'$.event_id')=?",
                (w.scope, current["event"]),
            ).fetchone()
        if row:
            state = json.loads(row[0])
            ids = state["groups"][current["group"]]["shot_ids"]
            context["shots"] = [
                {k: s.get(k) for k in ("actions", "anchors", "memory_topics")}
                for s in state["board"]["shots"]
                if s["shot_id"] in ids
            ]
    if current.get("review"):
        with w.store.tx(False) as db:
            votes = list(reviews.latest(db, w.scope).values())
            vote = next(v for v in votes if v["review_id"] == current["review"])
            attempts = [
                json.loads(raw)
                for (raw,) in db.execute(
                    """SELECT json_extract(snapshot, '$.groups') FROM v4_log WHERE scope=?
                AND json_extract(body,'$.type')='dispatched'
                AND json_extract(body,'$.payload.group_id')=? ORDER BY seq""",
                    (w.scope, vote["group_id"]),
                )
            ]
        for groups in attempts:
            task = groups[vote["group_id"]]["task"]
            if task["plan_revision_id"] != vote["plan_revision"]:
                continue
            if task["attempt_id"] == vote["attempt_id"]:
                shot = next(s for s in task["inputs"]["shots"] if s["shot_id"] == vote["shot_id"])
                context.update(
                    shot={k: shot.get(k) for k in ("actions", "anchors", "memory_topics")},
                    span=vote.get("group_ms"),
                    revision=task["inputs"].get("instruction", ""),
                )
                break
            for v in votes:
                if (
                    v["attempt_id"] == task["attempt_id"]
                    and v["shot_id"] == vote["shot_id"]
                    and v["use_id"] == vote["use_id"]
                    and v["verdict"] == "revise"
                    and v["note"]
                ):
                    previous = next(
                        (
                            k
                            for k, x in pool.items()
                            if x.get("review") == v["review_id"] and x.get("workflow") == job
                        ),
                        None,
                    )
                    if previous:
                        context["prior_problem"] = v["note"]
                        refs = [previous, source]
    if clean(dump(context)) != dump(context):
        raise HTTPException(422, "反馈包含敏感信息，请先修改")
    return context, refs


def update_context(w, feedback, facts):
    owner = w.store.root.parent
    context = {"facts": [dict(fact.model_dump(), index=i) for i, fact in enumerate(facts)]}
    if "requested_scope" in feedback:
        context["requested_scope"] = feedback["requested_scope"]
    project = w.snapshot()["project_id"]
    all_rules = memory.rules(owner)
    context["core_limit"] = get_settings().memory_core_chars
    context["core_used"] = sum(
        memory.core_size(r) for r in all_rules if r["status"] == "active" and r["tier"] == "core"
    )
    rules = {
        r["id"]: r
        for r in all_rules
        if r["status"] == "active"
        and (r["scope"] == "global" or (r["scope"] == "project" and r["selector"] == project))
    }
    # Bound the archive look-up for the write prompt as well as the read path.
    archived = [r for r in rules.values() if r["tier"] == "archive"]
    if len(archived) > get_settings().memory_top_k:
        from .memory_search import bm25

        scores = bm25(
            feedback["feedback"] + " " + " ".join(item.fact for item in facts),
            [" ".join(r.get(k, "") for k in ("problem", "condition", "desired")) for r in archived],
        )
        nearest = sorted(zip(scores, archived, strict=True), key=lambda pair: -pair[0])
        selected = {r["id"] for score, r in nearest[: get_settings().memory_top_k] if score > 0}
        rules = {k: r for k, r in rules.items() if r["tier"] == "core" or k in selected}
    context["rules"] = [
        {
            k: r.get(k)
            for k in (
                "id",
                "kind",
                "tier",
                "scope",
                "target",
                "topics",
                "problem",
                "condition",
                "desired",
                "exception",
            )
        }
        for r in rules.values()
    ]
    if clean(dump(context)) != dump(context):
        raise HTTPException(422, "记忆上下文含敏感信息")
    context["topics"] = list(get_args(MemoryTopic))
    context["targets"] = list(get_args(memory.Decision.model_fields["target"].annotation))
    return context, rules


def bind_decisions(result, facts):
    """Attach original evidence server-side. Each fact can authorize one proposal."""
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        raise TypeError("invalid update response")
    remaining = dict(enumerate(facts))
    items = []
    for decision in result["items"]:
        if not isinstance(decision, dict):
            raise TypeError("invalid decision")
        row = decision.copy()
        index = row.pop("index", None)
        if type(index) is not int or index not in remaining:
            raise ValueError("unknown or repeated fact")
        fact = remaining.pop(index)
        if (fact.intent == "forget") != (row.get("op") == "DEPRECATE"):
            raise ValueError("incompatible memory intent")
        row.update(quote=fact.quote, kind=fact.kind)
        items.append(row)
    return dict(result, items=items)


def proposals(result, refs, rules, context):
    out = []
    parsed = Result.model_validate(result)
    if clean(parsed.skip_reason) != parsed.skip_reason:
        raise ValueError("unsafe skip reason")
    seen = set()
    for item in parsed.items:
        if not item.quote.strip() or item.quote not in context["feedback"]:
            raise ValueError("missing feedback evidence")
        old = rules.get(item.id)
        if (item.op == "ADD" and item.id) or (item.op != "ADD" and not old):
            raise ValueError("unknown rule")
        if clean(dump(item.model_dump())) != dump(item.model_dump()):
            raise ValueError("unsafe output")
        scope = old["scope"] if old else item.scope
        if context.get("requested_scope", scope) != scope:
            raise ValueError("wrong requested scope")
        if old:
            if item.id in seen:
                raise ValueError("duplicate change")
            seen.add(item.id)
            if item.op != "DEPRECATE" and (item.scope != scope or item.target != old["target"]):
                raise ValueError("incompatible update")
        base = old or {}
        ids = list(dict.fromkeys([x["id"] for x in base.get("evidence", [])] + refs))
        fields = item.model_dump(exclude={"op", "id", "reason", "quote"})
        fields["tier"] = (
            base.get("tier") or item.tier or ("core" if item.kind == "preference" else "archive")
        )
        if old:
            fields["scope"] = old["scope"]
            fields["routing"] = old.get("routing", "scope")
        pause = item.op == "DEPRECATE"
        if not pause and not item.desired.strip():
            raise ValueError("empty action")
        cmd = memory.Decision(
            op="pause" if pause else "confirm",
            id=item.id,
            version=base.get("version", 0),
            evidence_ids=ids[-12:],
            **fields,
        )
        if not pause and any(
            all(
                r.get(k, "") == fields[k]
                for k in (
                    "scope",
                    "target",
                    "condition",
                    "desired",
                    "exception",
                    "problem",
                    "topics",
                )
            )
            for r in rules.values()
        ):
            continue
        if not any(p["cmd"] == cmd.model_dump() for p in out):
            out.append(
                {
                    "key": uid(),
                    "quote": item.quote,
                    "op": item.op,
                    "reason": item.reason,
                    "cmd": cmd.model_dump(),
                }
            )
    return {
        "refs": refs,
        "items": out,
        "skip_reason": ""
        if out
        else parsed.skip_reason or ("与已有规则重复" if parsed.items else "未发现可复用经验"),
    }


def process(w, source, model=None):
    owner, job = w.store.root.parent, w.store.root.name
    # Keep nested session paths below Windows path limits. Jobs use the full source ID.
    directory = w.store.root / "auto-memory" / source[:24]

    def call(role, data):
        if model is not None:
            return model(data)
        from .studio_engine import ask

        return ask(w, directory / role, role, data)

    stage = "extract"
    try:
        context, refs = collect(w, source)
        extracted = Extraction.model_validate(call("auto_memory", context))
        encoded = dump(extracted.model_dump())
        if clean(encoded) != encoded or any(
            item.quote not in context["feedback"] for item in extracted.items
        ):
            raise ValueError("invalid extraction evidence")
        if extracted.items:
            stage = "update"
            data, rules = update_context(w, context, extracted.items)
            result = bind_decisions(call("memory_update", data), extracted.items)
        else:
            rules = {}
            result = extracted.model_dump()
        body = proposals(result, refs, rules, context)
        state = "ready" if body["items"] else "noop"
    except Exception as exc:  # noqa: BLE001 - isolate failed extraction from production
        state = "failed"
        body = {"error": type(exc).__name__, "stage": stage}
    with closing(connect(owner)) as db, db:
        db.execute(
            "UPDATE auto_jobs SET state=?,body=?,stamp=? WHERE job=? AND source=? AND state='running'",
            (state, dump(body), time(), job, source),
        )


def pump(w):
    owner, job = w.store.root.parent, w.store.root.name
    try:
        while True:
            with lock, closing(connect(owner)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT source FROM auto_jobs WHERE job=? AND state='queued' ORDER BY stamp LIMIT 1",
                    (job,),
                ).fetchone()
                if not row:
                    running.discard(w.store.root)
                    return
                db.execute(
                    "UPDATE auto_jobs SET state='running',stamp=? WHERE job=? AND source=?",
                    (time(), job, row[0]),
                )
            process(w, row[0])
    except Exception:
        with lock:
            running.discard(w.store.root)
        log.exception("Auto memory worker stopped")


def queue(w, source, retry=False):
    owner, job = w.store.root.parent, w.store.root.name
    with lock:
        with closing(connect(owner)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO auto_jobs VALUES(?,?,'queued',?,'{}')", (job, source, time())
            )
            if retry:
                db.execute(
                    """UPDATE auto_jobs SET state='queued' WHERE job=? AND source=?
                    AND (state='failed' OR (state='running' AND stamp<?))""",
                    (job, source, time() - 300),
                )
        if w.store.root not in running:
            running.add(w.store.root)
            threading.Thread(target=pump, args=(w,), daemon=True).start()


def learn(w, review):
    if review["verdict"] not in ("like", "revise") or not review["note"].strip():
        return
    try:
        source = memory.token(memory.review_source(w.store.root.name, review))
        queue(w, source)
    except Exception:
        log.exception("Could not queue review for auto memory")


def learn_edit(w, payload, event):
    try:
        queue(w, memory.token(memory.edit_source(w.store.root.name, payload, event)))
    except Exception:
        log.exception("Could not queue edit for auto memory")


def panel(w, pool):
    owner, job = w.store.root.parent, w.store.root.name
    with closing(connect(owner)) as db:
        rows = db.execute(
            "SELECT source,state,stamp,body FROM auto_jobs WHERE job=? ORDER BY stamp DESC", (job,)
        ).fetchall()
    result = []
    for source, state, stamp, raw in rows:
        data = json.loads(raw)
        if source not in pool or any(k not in pool for k in data.get("refs", [])):
            continue
        if state == "running" and stamp < time() - 300:
            state = "failed"
        result.append(dict(source=source, state=state, **data))
    return result


class Action(BaseModel):
    tier: memory.Tier | None = None
    source: str
    key: str = ""
    op: Literal["retry", "accept", "dismiss"]


def act(w, body):
    owner, job = w.store.root.parent, w.store.root.name
    pool = memory.evidence(owner)
    if pool.get(body.source, {}).get("workflow") != job:
        raise HTTPException(409, "反馈已变化")
    if body.op == "retry":
        queue(w, body.source, True)
        return
    with closing(connect(owner)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT body FROM auto_jobs WHERE job=? AND source=? AND state='ready'",
            (job, body.source),
        ).fetchone()
        data = json.loads(row[0]) if row else {}
        item = next(
            (x for x in data.get("items", []) if x["key"] == body.key and not x.get("decision")),
            None,
        )
        if not item or any(k not in pool for k in data["refs"]):
            raise HTTPException(409, "建议或反馈已变化")
        if body.op == "accept":
            cmd = memory.Decision.model_validate(item["cmd"])
            if body.tier:
                cmd.tier = body.tier
            if (
                not cmd.id
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='v41_suggestions'"
                ).fetchone()
            ):
                latest = {
                    r["id"]: r
                    for (raw,) in db.execute("SELECT body FROM v41_suggestions ORDER BY rowid")
                    for r in [json.loads(raw)]
                }
                for r in latest.values():
                    if (
                        r["status"] == "active"
                        and r["scope"] == cmd.scope
                        and (cmd.scope == "global" or r["selector"] == w.snapshot()["project_id"])
                        and all(
                            r.get(k, "") == getattr(cmd, k)
                            for k in ("target", "condition", "desired", "exception", "problem")
                        )
                        and sorted(r.get("topics", [])) == sorted(cmd.topics)
                    ):
                        raise HTTPException(409, "同一偏好已经启用，可以忽略本条建议")
            committed = memory.commit_decision(db, w.snapshot()["project_id"], cmd, pool)
            item["cmd"]["tier"] = committed.get("tier", "core")
        item["decision"] = body.op
        db.execute(
            "UPDATE auto_jobs SET body=? WHERE job=? AND source=?", (dump(data), job, body.source)
        )

    if body.op == "accept" and cmd.op == "confirm":
        from . import consolidation

        consolidation.schedule(w)


class Direct(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    note: str = Field(min_length=1, max_length=1500)
    scope: Literal["global", "project"]
    request_id: str = Field(pattern=r"^[a-zA-Z0-9-]{1,64}$")


def direct(w, body):
    owner, job = w.store.root.parent, w.store.root.name
    if clean(body.note) != body.note:
        raise HTTPException(422, "请先移除敏感信息")
    source = memory.token([job, "direct", body.request_id])
    with closing(connect(owner)) as db, db:
        inserted = db.execute(
            "INSERT OR IGNORE INTO auto_explicit VALUES(?,?,?,?)",
            (source, job, body.note, body.scope),
        ).rowcount
        if not inserted:
            row = db.execute(
                "SELECT note,scope FROM auto_explicit WHERE source=?", (source,)
            ).fetchone()
            if row != (body.note, body.scope):
                raise HTTPException(409, "请求编号已使用")
            return source
        db.execute("INSERT INTO auto_jobs VALUES(?,?,'running',?,'{}')", (job, source, time()))
    process(w, source)
    return source


def install(app, host, guard):
    from . import consolidation

    consolidation.install(app, host, guard)

    @app.post("/v4/jobs/{key}/auto-memory/direct")
    def remember(key: str, request: Request, body: Direct):
        guard(request)
        return {"source": direct(host._authorized(key, request), body)}

    @app.post("/v4/jobs/{key}/auto-memory")
    def update(key: str, request: Request, body: Action):
        guard(request)
        act(host._authorized(key, request), body)
        return {"ok": True}
