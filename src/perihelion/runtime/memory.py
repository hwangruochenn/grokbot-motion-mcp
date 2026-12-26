"""Owner-local memory. Evidence is read-only; only explicit actions publish rules."""
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..config import get_settings
from ..observability.v4 import clean
from . import choice_memory, learning, memory_feedback, reviews
from .contracts import MemoryTopic
from .store import digest, dump, uid


def token(data):
    return digest(dump(data).encode())


def review_source(job, v):
    return {"kind": "评价", "source": job, "note": v["note"], "workflow": job, "group": v["group_id"],
                "shot": v["shot_id"], "attempt": v["attempt_id"], "review": v["review_id"],
                "verdict": v["verdict"], "span": v["group_ms"],
                "clip": v.get("clip_ref") if v["adoption"] in ("yes", "partial") else None}


def edit_source(job, p, event):
    return {"kind": "修改", "source": job, "note": p["instruction"], "workflow": job,
                "group": p["group_id"], "event": event}


def evidence(owner, impacts=None):
    from .curated_library import list_cards
    from .taste import records

    choices = records(owner)
    items = {}

    def add(kind, source, note, **meta):
        if not note.strip():
            return
        row = dict(kind=kind, source=source, note=note, **meta)
        key = token(row)
        items[key] = dict(row, id=key)

    for card in list_cards(owner):
        key = "own/" + card["id"]
        if choices.get(key, {}).get("state") == "trash":
            continue
        add("精选", key, card["note"], card=key, workflow=card["workflow_id"],
            group=card["group_id"], attempt=card["attempt_id"], title=card["title"],
            duration=card["duration_ms"])
    for key, entry in choices.items():
        if entry.get("state") in ("low", "trash"):
            continue
        for clip in entry.get("clips", []):
            add("选段", key, clip.get("note") or "", card=key,
                clip=f"{clip['clip_uid']}@{clip['clip_version']}",
                span=[clip["start"],clip["end"]], scene=(clip.get("recipe") or {}).get("scene"))
    for path in sorted(owner.glob("*/runtime.sqlite3")):
        job = path.parent.name
        if not re.fullmatch("[0-9a-f]{32}",job) or path.resolve().parent.parent != owner.resolve():
            continue
        with learning.readonly(path) as c:
            c.execute("BEGIN")
            scope = "v4:" + dump([job, job])
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name='v4_log'").fetchone():
                continue
            if impacts is not None and c.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='v41_memory_context'").fetchone():
                memory_feedback.collect(c, scope, job, impacts)
            edits = []
            for raw, in c.execute("SELECT body FROM v4_log WHERE scope=? AND "
                                  "json_extract(body,'$.type') IN ('edit','undo') ORDER BY seq", (scope,)):
                event = json.loads(raw)
                if event["type"] == "undo":
                    if edits:
                        edits.pop()
                elif event.get("actor") == "user":
                    edits.append(event)
            for event in edits:
                p = event["payload"]
                if p.get("scope","once") == "once":
                    add(**edit_source(job, p, event["event_id"]))
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name='v41_reviews'").fetchone():
                continue
            for v in reviews.latest(c,scope).values():
                add(**review_source(job, v))
    path = owner / "learning.db"
    if path.exists():
        with learning.readonly(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='auto_explicit'").fetchone():
                for key, job, note, scope in db.execute("SELECT source,job,note,scope FROM auto_explicit"):
                    items[key] = {"id": key, "kind": "主动记忆", "source": job, "workflow": job,
                                      "note": note, "requested_scope": scope}
    return items


def draft(item):
    note = item["note"]
    result = {"target": "motion", "condition": "", "desired": "", "exception": "", "interval": None}
    span = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|s)?\s*(?:至|到|[-–~])\s*(\d+(?:\.\d+)?)\s*(?:秒|s)", note, re.IGNORECASE)
    if span and item.get("duration") and all(len(x)<12 for x in span.groups()):
        a,b = [round(float(x)*1000) for x in span.groups() if len(x)<12]
        if 0 <= a < b <= item["duration"]:
            result["interval"] = [a,b]
    if re.search("不要|不喜欢|别再|取消",note):
        return result
    if re.search("截图|图片",note) and "放大" in note and re.search(r"数字|数据|倍|数值",note):
        result.update(target="focus",topics=["image"],condition="展示截图中有依据的关键数字时",
                      desired="先呈现完整截图，再从原位置放大关键数字，留出阅读时间。",
                      exception="无法确认数字位置或要求保留全图时不放大")
    elif "背景" in note and re.search("淡化|变暗|弱化",note) and "结论" in note:
        result.update(target="entry",topics=["background","copy"],condition="由演示转入结论时",desired="弱化背景，让结论在画面中央出现。")
    elif "进度条" in note and "对比" in note:
        result.update(target="layout",topics=["chart"],condition="展示多个可比较数值时",desired="用共同尺度和基线，依次展开横向进度条。",
                      exception="单位或统计口径不同则分开展示")
    return result


MemoryKind = Literal["preference", "feedback", "technique", "reference"]


Tier = Literal["core", "archive"]


def core_size(row):
    return sum(len(row.get(k) or "") for k in ("problem", "condition", "desired", "exception"))


def assign_tiers(rows):
    """Old active rules keep their original order. Overflow stays searchable."""
    used = 0
    limit = get_settings().memory_core_chars
    for row in rows:
        row.setdefault("tier", "core")
        if row["status"] == "active" and row["tier"] == "core":
            size = core_size(row)
            if used + size > limit:
                row["tier"] = "archive"
                row["overflow"] = True
            else:
                used += size
    return used


def latest_rows(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v41_suggestions'").fetchone():
        return {}
    return {key:json.loads(body) for key,body in db.execute(
        "SELECT id,body FROM v41_suggestions ORDER BY rowid")}


class Decision(BaseModel):
    tier: Tier | None = None
    kind: MemoryKind | None = None
    model_config = ConfigDict(extra="forbid",strict=True)
    op: Literal["save","confirm","pause","resume","delete"]
    id: str = Field(default="", max_length=64)
    version: int = Field(default=0,ge=0)
    evidence_ids: list[str] = Field(default_factory=list,max_length=12)
    target: Literal["entry","focus","layout","motion","timing","transition","color",
                    "selection","wording","accuracy","typography","visibility"] = "motion"
    topics: list[MemoryTopic] = Field(default_factory=list, max_length=12)
    routing: Literal["scope", "material_focus"] = "scope"
    scope: Literal["project","scene","card","clip","global"] = "project"
    scene: Literal["","contrast","demo","composition","selection","steps","hook","summary","pain","general"] = ""
    problem: str = Field(default="",max_length=240)
    condition: str = Field(default="",max_length=240)
    desired: str = Field(default="",max_length=500)
    exception: str = Field(default="",max_length=240)


def history(owner):
    path = owner / "learning.db"
    if not path.exists():
        return []
    with learning.readonly(path) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='v41_suggestions'").fetchone():
            return []
        return [json.loads(x[0]) for x in c.execute("SELECT body FROM v41_suggestions ORDER BY rowid")]


def rules(owner, as_of=None):
    rows = [x for x in {x["id"]:x for x in history(owner) if not as_of or x["at"]<=as_of}.values()
            if x["status"]!="deleted"]
    assign_tiers(rows)
    return rows


def decide(owner, project, cmd):
    pool = evidence(owner)
    with closing(sqlite3.connect(owner/"learning.db")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return commit_decision(db, project, cmd, pool)


def commit_decision(c, project, cmd, pool):
    """Caller holds the learning database write transaction."""
    c.execute("CREATE TABLE IF NOT EXISTS v41_suggestions(id TEXT, version INTEGER, body TEXT,"
              "PRIMARY KEY(id,version))")
    raw = c.execute("SELECT body FROM v41_suggestions WHERE id=? ORDER BY version DESC LIMIT 1",
                    (cmd.id,)).fetchone()
    old = json.loads(raw[0]) if raw else {}
    if (cmd.version != old.get("version",0) or bool(cmd.id)!=bool(old) or old.get("status")=="deleted"
            or (old.get("scope")=="project" and old.get("selector")!=project)):
        raise HTTPException(409,"规则已变化，请刷新")
    if cmd.op in ("save","confirm"):
        if cmd.routing == "material_focus" and cmd.target != "focus":
            raise HTTPException(422, "资料聚焦筛选仅用于视觉焦点偏好")
        refs = list(dict.fromkeys(cmd.evidence_ids))
        if not refs or any(k not in pool for k in refs):
            raise HTTPException(409,"证据缺失或已更新，请重新选择")
        sources = [pool[k] for k in refs]
        fields = {k:getattr(cmd,k).strip() for k in ("condition","desired","exception")}
        if cmd.problem.strip():
            fields["problem"] = cmd.problem.strip()
        if not fields["desired"] or any(clean(v)!=v for v in fields.values() if v):
            raise HTTPException(422,"请填写偏好并移除敏感内容")
        selector = {"project":project,"scene":cmd.scene,"global":"*"}.get(cmd.scope)
        if cmd.scope in ("clip","card"):
            keys = {x.get(cmd.scope) for x in sources}
            selector = next(iter(keys)) if len(keys)==1 else None
        if not selector:
            raise HTTPException(422,"请选择场景或匹配的来源")
        row = dict(kind=cmd.kind or old.get("kind","feedback"), id=cmd.id or uid(), target=cmd.target, scope=cmd.scope,selector=selector,
                   topics=sorted(set(cmd.topics)), evidence=sources, draft=draft(sources[0]), routing=cmd.routing, **fields,
                   status="active" if cmd.op=="confirm" else "candidate")
    else:
        transitions = {"pause":("active","paused"),"resume":("paused","active")}
        if not old or (cmd.op!="delete" and old["status"]!=transitions[cmd.op][0]):
            raise HTTPException(409,"状态已变化")
        if cmd.op=="resume" and any(x["id"] not in pool for x in old["evidence"]):
            raise HTTPException(409,"证据已变更，请重新选择再确认")
        row = dict(old,status="deleted" if cmd.op=="delete" else transitions[cmd.op][1])
    if cmd.op in ("save","confirm","resume"):
        latest = latest_rows(c)
        used = assign_tiers(latest.values())
        prior = latest.get(cmd.id, {})
        if prior.get("status") == "active" and prior["tier"] == "core":
            used -= core_size(prior)
        row["tier"] = cmd.tier or prior.get("tier", "core")
        if row["status"] == "active" and row["tier"] == "core":
            excess = used + core_size(row) - get_settings().memory_core_chars
            if excess > 0:
                raise HTTPException(409,f"核心记忆超出 {excess} 字符。请精简正文、选择归档或先整理档案。")
    row.update(version=cmd.version+1, at=datetime.now(UTC).isoformat())
    c.execute("INSERT INTO v41_suggestions VALUES(?,?,?)",(row["id"],row["version"],dump(row)))
    return row


RANK = {"project":0, "clip":1, "card":2, "pattern":3, "scene":3, "global":4}
PATTERNS = {"entry":"入场|进入|开场|出现|淡入|展开", "focus":"放大|聚焦|突出|强调|定位",
            "transition":"切换|转场|淡出|过渡", "layout":"排列|布局|并排|分栏|对比",
            "motion":"移动|运动|滑动|旋转|弹跳|平移|缩放|动效",
            "color":"颜色|色彩|配色|色调|饱和度|暖色|冷色|高亮",
            "timing":"节奏|停留|等待|逐一|依次"}


def catalog(owner, prefs):
    entries = [x for x in rules(owner) if x["status"]=="active"]
    if hasattr(prefs, "list"):
        for p in prefs.list("active"):
            selector = p["selector"]
            for k,v in p["rule"].items():
                entries.append({"id": p["preference_id"],"version": p["version"],"scope": p["scope"],
                                    "selector": next(iter(selector.values()),"*"), "filters": selector,
                                    "target": selector.get("pattern_id") or k,"desired": v})
    for p in choice_memory.principles(owner):
        if p["status"]=="active":
            entries.append({"id": p["id"],"version": p["version"],"scope": "global" if p["scene"]=="*" else "scene",
                                "selector": p["scene"],"target": p["kind"]+"."+p["label"],"desired": p["rule"]})
    for entry in entries:
        entry["evidence_count"] = len(entry.get("evidence") or ())
    return entries


def focus_signal(instruction, material=None):
    """Only explicit author instructions, never narration, model actions or grader labels.

    None means assets have not been assigned yet (director). False means known empty.
    """
    if re.search(r"(?:不(?:要|用|得|许|可)?|禁止|避免|无需|请勿|别)\s*(?:再|做|进行|局部|任何){0,2}"
                 r"(?:缩放|放大|裁切|裁剪)|保持原尺寸|始终保留全图", instruction):
        return "explicit"
    if material is False or re.search(
        r"仅作|只作为|(?:作为|用作|虚化)背景|无需阅读|仅供装饰|只做装饰", instruction
    ):
        return "irrelevant"
    if re.search("读清|看清|找到|指出|辨认|原文|细节|聚焦", instruction):
        return "evidence"
    return "uncertain"


PINNED = {"project", "clip", "card"}


def payload_bytes(row):
    return sum(len(str(row.get(k) or "").encode()) for k in ("condition", "desired", "exception", "problem"))


def _terms(text):
    return set(re.findall(r"(?=([一-鿿]{2}|\b[a-z0-9]+\b))", text.lower()))


def resolve_context(entries, project, *, scenes=(), cards=(), clips=(), text="", current=None,
                    signal="uncertain", action_targets=(), max_soft_rules: int = 3, soft_budget_bytes: int = 720,
                    max_total_bytes: int = 2400, route_decisions=None, capture=False, topics=(), legacy_policy=False, budgeted=True):
    support = {}
    valid_targets = {t for t in action_targets if isinstance(t, str) and t in PATTERNS}
    patterns = {k for k,v in PATTERNS.items() if re.search(v,text)}
    if "hook" in scenes:
        patterns.add("entry")
    values = dict(project={project},scene=set(scenes),clip=set(clips),card=set(cards),
                  pattern=patterns | valid_targets, **{"global":{"*"}})
    candidates, skipped, conflicts, effective = {}, [], [], []
    route_candidates, route_outcomes = [], []
    for rule in entries:
        scope = rule["scope"]
        filters = rule.get("filters")
        if filters is not None:
            match = all(v in values[k.removesuffix("_id").removesuffix("_uid")] for k,v in filters.items())
        else:
            match = rule["selector"] in values[scope]
        if not match:
            continue
        row = {k:rule.get(k,"") for k in ("id","version","scope","selector","target","condition","desired","exception")}
        if rule.get("tier"):
            row["tier"] = rule["tier"]
        if not legacy_policy and rule.get("problem"):
            row["problem"] = rule["problem"]
        if not legacy_policy and rule.get("topics"):
            row["topics"] = rule["topics"]
            if topics and set(topics).isdisjoint(row["topics"]):
                skipped.append(dict(row, reason="topic"))
                continue
        if rule.get("routing") == "material_focus" and row["target"] == "focus":
            row["routing"] = "material_focus"
        support[row["id"], row["target"]] = rule.get("evidence_count", len(rule.get("evidence") or ()))
        candidates.setdefault(row["target"],[]).append(row)
    def admit(row, blocked=False):
        route_candidates.append(row)
        decision = (route_decisions or {}).get(rule_key(row), {})
        verdict = decision.get("decision", "legacy")
        reason = None
        if verdict == "skip":
            reason = decision.get("guard") or "semantic_skip"
        elif blocked and not decision:
            reason = "explicit"
        elif (verdict != "apply" and row.get("routing") == "material_focus"
              and signal in ("explicit", "irrelevant")):
            reason = signal
        route_outcomes.append({"key": list(rule_key(row)), "apply": reason is None,
                               "reason": reason, "decision": verdict})
        if reason:
            skipped.append(dict(row, reason=reason))
        return not reason

    # Only frozen v1/v2 snapshots resolve priority before checking applicability.
    groups = {}
    for target, rows in candidates.items():
        if current and target in current:
            skipped.extend(dict(x, reason="current") for x in rows)
            continue
        if legacy_policy:
            groups[target] = rows
            continue
        # Without individual decisions protect against falling back to an
        # unguarded default when the user explicitly prohibited zoom.
        blocked = (signal == "explicit" and target == "focus"
                   and any(r.get("routing") == "material_focus" for r in rows))
        for row in rows:
            if not admit(row, blocked):
                continue
            # Allow compatible actions approved together. Without a verdict,
            # arbitrate only within the same stated conditions and topics.
            key = (target, tuple(row.get("topics", ())), row["condition"], row["exception"])
            if (route_decisions or {}).get(rule_key(row), {}).get("decision") == "apply":
                key += (row["desired"],)
            groups.setdefault(key, []).append(row)
    for rows in groups.values():
        best = min(RANK[x["scope"]] for x in rows)
        top = [x for x in rows if RANK[x["scope"]] == best]
        skipped.extend(dict(x, reason="priority") for x in rows if RANK[x["scope"]] != best)
        if len({(x["desired"], x["condition"], x["exception"], x.get("routing")) for x in top}) > 1:
            conflicts.extend(top)
            continue
        if not legacy_policy or admit(top[0]):
            effective.append(top[0])
        skipped.extend(dict(x, reason="duplicate") for x in top[1:])
    terms = _terms(text)

    def priority(row):
        target = row["target"]
        structured_hit = target in valid_targets
        lexical_hit = target in patterns or (target == "focus" and signal == "evidence")
        overlap = terms & (_terms(row["condition"]) | _terms(str(row["desired"])))
        relevance = 6 * int(structured_hit) + 4 * int(lexical_hit) + min(len(overlap), 3)
        evidence = min(support[row["id"], target], 5)
        # One preference ID can supply multiple targets.
        return (RANK[row["scope"]], -relevance, -evidence, token(row["id"]), token(target))

    selected = [] if budgeted else effective.copy()
    total = soft_bytes = soft_count = 0
    for row in (sorted(effective, key=priority) if budgeted else ()):
        size = payload_bytes(row)
        soft = row["scope"] not in PINNED
        if total + size > max_total_bytes or (
            soft and (soft_count >= max_soft_rules or soft_bytes + size > soft_budget_bytes)
        ):
            skipped.append(dict(row, reason="budget"))
            continue
        selected.append(row)
        total += size
        if soft:
            soft_count += 1
            soft_bytes += size
    # Preserve display order only after admission is final.
    selected.sort(key=lambda row: (RANK[row["scope"]], row["target"], row["id"]))
    result = {"effective": selected,"conflicts": conflicts,"skipped": skipped,
                  "scenes": sorted(values["scene"]), "focus_signal": signal}
    if capture:
        if topics:
            result["topics"] = sorted(set(topics))
        result.update(scope_matches=[r for rows in candidates.values() for r in rows],
                      route_candidates=route_candidates, route_outcomes=route_outcomes)
    return dict(result,digest=token(result))


def rule_key(row):
    return row["id"], row["version"], row["target"]


def scene_tags(segment):
    return sorted({x for x in [learning.context(segment),(segment.get("frame") or {}).get("discourse_tag")] if x})


def shot_inputs(state, task, *, direction="", material=None, notes=()):
    result = {}
    instruction = "\n".join(filter(None, [direction, *notes, task.inputs.get("instruction")]))
    signal = focus_signal(instruction, material)
    for shot in task.inputs["shots"]:
        sid = shot.get("shot_id",str(len(result)))
        uses = [u for u in task.inputs.get("design_uses",[]) if u["shot_id"]==sid]
        cards = [x["card_uid"] for x in shot.get("card_refs",[])]
        cards.extend("own/"+x for x in shot.get("curated_card_ids",[]))
        cards.extend(x["clip"].get("source") for x in uses)
        tags = {tag for seg in shot.get("segment_ids",[]) for tag in state.get("segment_scenes",{}).get(seg,[])}
        text = " ".join(x.get("action","") for x in shot.get("actions",[]))
        result[sid] = dict(scenes=sorted(tags), cards=cards,
                           clips=[x["clip_ref"] for x in uses], text=text, signal=signal,
                           **({"topics":shot["memory_topics"]} if shot.get("memory_topics") else {}),
                           action_targets=shot.get("action_targets") or ())
    return result


def shot_context(entries, state, task, *, direction="", material=None, notes=()):
    return {sid: resolve_context(entries, state["project_id"], **kwargs)
            for sid, kwargs in shot_inputs(state, task, direction=direction,
                                           material=material, notes=notes).items()}


def record(w, key, snapshot, *, task=None):
    if not hasattr(w,"store"):
        return
    with w.store.tx() as c:
        if task is not None and getattr(w, "lease", None):
            from . import work_queue
            if not work_queue.owns(c, w, task.attempt_id) or not work_queue.current(w._load(c), task):
                raise work_queue.Superseded()
        c.execute("INSERT OR IGNORE INTO v41_memory_context VALUES(?,?,?,?)",
                  (w.scope,key,datetime.now(UTC).isoformat(),dump(snapshot)))


def contexts(w):
    with w.store.tx(False) as c:
        return [{"key": k,"at": t,"items": json.loads(raw)} for k,t,raw in c.execute(
            "SELECT ref,at,body FROM v41_memory_context WHERE scope=? ORDER BY rowid DESC",(w.scope,))]


def panel(w):
    owner = w.store.root.parent
    impacts = {}
    pool = evidence(owner, impacts)
    project = w.snapshot()["project_id"]
    all_rules = rules(owner)
    visible = [dict(x,stale=any(s["id"] not in pool for s in x["evidence"])) for x in all_rules
               if x["scope"]!="project" or x["selector"]==project]
    available = memory_feedback.attach(owner, visible, impacts)
    clusters = {}
    for x in pool.values():
        suggestion = draft(x)
        x["suggestion"] = suggestion
        if suggestion["desired"] and x["kind"]!="修改" and x.get("verdict","like")=="like":
            clusters.setdefault(token(suggestion),{}).setdefault(x["source"],x)
    for rule in visible:
        rule["opposing"] = [other["desired"] for other in visible
                             if other["status"]=="active" and other["id"]!=rule["id"]
                             and (other["scope"],other["selector"],other["target"]) ==
                                 (rule["scope"],rule["selector"],rule["target"])
                             and other.get("topics", []) == rule.get("topics", [])
                             and other["condition"] == rule["condition"] and other["exception"] == rule["exception"]
                             and (any(other[k]!=rule[k] for k in ("desired","condition","exception"))
                                  or other.get("routing","scope") != rule.get("routing","scope"))]
    from . import auto_memory, consolidation
    profile = {}
    for row in visible:
        if row["status"] == "active" and row["tier"] == "core":
            profile.setdefault(row["target"], []).append(row["id"])
    return {"profile":profile, "consolidate_every":get_settings().memory_consolidate_every, "capacity":{"used":sum(core_size(r) for r in all_rules
                if r["status"]=="active" and r["tier"]=="core"),"limit":get_settings().memory_core_chars},
            "consolidation":consolidation.panel(w), "auto": auto_memory.panel(w,pool), "job": w.store.root.name, "evidence": list(pool.values()), "rules": visible, "contexts": contexts(w),
                "evaluations_available": available, "evaluation_labels": memory_feedback.LABELS,
                "recurring": [[x["id"] for x in group.values()][:12] for group in clusters.values() if len(group)>1]}


def install(app, host, guard):
    @app.get("/v4/jobs/{key}/memory")
    def memory_panel(key:str,request:Request):
        guard(request)
        return panel(host._authorized(key,request))

    @app.post("/v4/jobs/{key}/memory")
    def change_memory(key:str,request:Request,body:Decision):
        guard(request)
        w = host._authorized(key,request)
        result = decide(w.store.root.parent, w.snapshot()["project_id"],body)
        if result["status"]=="active":
            from . import consolidation
            consolidation.schedule(w)
        return result
