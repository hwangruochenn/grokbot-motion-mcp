"""Owner-local routing evidence and one isolated semantic judgment per batch."""

import json
import re
from datetime import UTC, datetime
from time import monotonic

from ..config import get_settings
from . import memory, memory_search, work_queue
from .store import dump

POLICY = "memory-router.v3"
INDEX = "memory-index.v1"
DIRECT = "memory-direct.v1"
HYBRID = "memory-hybrid.v1"


def strategy(cfg, route_model):
    if route_model is not None or cfg.memory_mode == "semantic":
        return POLICY
    if cfg.memory_mode == "index":
        return INDEX
    return HYBRID if cfg.memory_mode == "hybrid" else DIRECT


def inject(index, cases, local, policy, cfg, owner, embedder):
    pools = {}
    decisions = {}
    for key, (sid, row) in index.items():
        if key in local and local[key]["decision"] == "skip":
            decisions[key] = local[key]
            continue
        hard = guard(row, cases[sid]["context"])
        if hard:
            decisions[key] = {"decision": "skip", "guard": hard, "reason": "当前明确限制"}
        else:
            pools.setdefault(sid, []).append((key, row))
    trace = {}
    if policy == HYBRID and pools:
        trace = memory_search.rank(owner, cfg, cases, pools, embedder=embedder)
    if policy == DIRECT:
        archives = {
            sid: [(key, row) for key, row in rows if row.get("tier") == "archive"]
            for sid, rows in pools.items()
        }
        archives = {sid: rows for sid, rows in archives.items() if rows}
        if archives:
            trace = memory_search.rank(owner, cfg or get_settings(), cases, archives, archive_only=True)
            for sid, result in trace.items():
                result["pinned"] = [k for k,r in pools[sid] if r.get("tier") != "archive"]
                result["selected"] = result["pinned"] + result["selected"]
    for sid, rows in pools.items():
        chosen = set(trace[sid]["selected"]) if sid in trace else None
        for key, row in rows:
            if chosen is None or key in chosen:
                decisions[key] = {"decision": "apply", "reason": "交给生成模型判断条件与例外"}
            else:
                decisions[key] = {"decision": "skip", "guard": "retrieval", "reason": "未进入检索结果"}
    return decisions, trace


def shot_cases(state, task, *, direction, assets, notes, subtitles):
    inputs = memory.shot_inputs(state, task, direction=direction, material=bool(assets), notes=notes)
    media = [{k: a[k] for k in ("id", "name", "type", "size", "sha256", "recommended", "folder_candidate")
              if k in a} for a in assets]
    cases = {}
    for i, shot in enumerate(task.inputs["shots"]):
        sid = shot.get("shot_id", str(i))
        cues = [x.model_dump() for x in subtitles
                if x.start_ms < shot["end_ms"] and x.end_ms > shot["start_ms"]]
        quotes = list(dict.fromkeys(a["quote"] for a in shot.get("anchors", []) if a.get("quote")))
        cases[sid] = {
            "match": inputs[sid],
            "context": {"narration": " ".join(x["text"] for x in cues) or " ".join(quotes),
                        "subtitles": cues, "shot": shot,
                        "project_instruction": direction,
                        "group_instruction": task.inputs.get("instruction") or "",
                        "material_instruction": "\n".join(n for n in notes if n),
                        "materials": media, "material_available": bool(assets)},
        }
    return cases


def segment_cases(segments, subtitles, tags, direction):
    by_id = {x["id"]: x for x in subtitles}
    return {seg["segment_id"]: {
        "match": {**({"topics": seg["memory_topics"]} if seg.get("memory_topics") else {}),
                  "scenes": tags[seg["segment_id"]], "text": seg.get("structure_hint") or "",
                  "signal": memory.focus_signal(direction)},
        "context": {"narration": " ".join(by_id[k]["text"] for k in seg["subtitle_ids"] if k in by_id),
                    "segment": seg, "project_instruction": direction, "group_instruction": "",
                    "material_instruction": "", "materials": [], "material_available": None},
    } for seg in segments}


def request_for(cases, baseline):
    payload, index = [], {}
    for sid, case in cases.items():
        candidates = []
        for row in baseline[sid]["route_candidates"]:
            key = f"r{len(index)}"
            index[key] = (sid, row)
            candidates.append({"candidate_id": key, **row})
        if candidates:
            payload.append({"shot_id": sid, **case["context"], "candidate_memories": candidates})
    return {"request": "逐条判断候选长期偏好在对应镜头是否适用。",
            "cases": payload}, index


def validate(response, index):
    if not isinstance(response, dict) or not isinstance(response.get("decisions"), list):
        raise TypeError("missing memory decisions")
    decisions = {}
    for row in response["decisions"]:
        if not isinstance(row, dict):
            raise TypeError("invalid memory decision")
        key = row.get("candidate_id")
        if (not isinstance(key, str) or key not in index or key in decisions
                or row.get("decision") not in ("apply", "skip", "uncertain")
                or not isinstance(row.get("reason"), str)):
            raise ValueError("invalid or duplicate memory decision")
        decisions[key] = {"decision": row["decision"], "reason": row["reason"][:500]}
    if decisions.keys() != index.keys():
        raise ValueError("incomplete memory decisions")
    return decisions


# Only unconditional instructions may bypass semantic review. Keep object-specific
# and time-dependent clauses intact for the model, including revoked restrictions.
CONDITIONAL = re.compile(
    r"除|例外|只在|仅限|如果|否则|仅当|(?:可以|(?<!不)允许).{0,10}(?:放大|缩放|裁切|裁剪)|取消|撤销|作废|失效|解除|"
    r"不再|改为|改成|改用|之前|原先|过去|此前|并非|不是|先|随后|之后|最后|"
    r"unless|except|instead|previous", re.IGNORECASE
)
PROHIBITION = re.compile(
    r"(?:请)?(?:(?:全片|全组|所有镜头)\s*)?(?:(?:禁止|不要|请勿|不得|不许|不允许|避免)"
    r"\s*(?:任何|局部)?(?:缩放|放大|裁切|裁剪)(?:或裁切|或裁剪)?|"
    r"保持原尺寸|始终保留全图|(?:全程)?维持原大小|尺寸锁死|大小不变)"
)


def instructions(context):
    return "\n".join(context[k].strip() for k in (
        "project_instruction", "group_instruction", "material_instruction"
    ) if context[k]).strip(" \n。！!")


def sole_asset(context):
    media = context.get("materials", [])
    if len(media) != 1:
        return ""
    return (media[0].get("name") or "").rsplit(".", 1)[0]


def guard(row, context):
    """A global prohibition overrides a model vote, even after a reading request."""
    missing = row.get("routing") == "material_focus" and context["material_available"] is False
    default = "irrelevant" if missing else None
    desired = str(row["desired"])
    if not re.search("放大|缩放|裁切|裁剪", desired) or memory.focus_signal(desired) == "explicit":
        return default
    text = instructions(context)
    if CONDITIONAL.search(text):
        return default
    name = sole_asset(context)
    for part in re.split(r"[，,。；;！!\n]", text):
        clause = part.strip().removeprefix("但").strip()
        if PROHIBITION.fullmatch(clause):
            return "explicit"
        if name and (PROHIBITION.fullmatch(clause.removeprefix(name))
                     or PROHIBITION.fullmatch(clause.removesuffix(name))):
            return "explicit"
    return default


def local_decision(row, context, single):
    text = instructions(context)
    name = sole_asset(context)
    hard = guard(row, context)
    # Bare limits and limits bound to the only asset are unambiguous. Mixed
    # instructions still get a semantic pass followed by the host guard.
    if hard and (context["material_available"] is False or PROHIBITION.fullmatch(text)
                 or (single and name and name in text)):
        return {"decision": "skip", "guard": hard,
                "reason": "未提供素材" if hard == "irrelevant" else "当前指令明确禁止"}
    if row.get("routing") != "material_focus" or hard or CONDITIONAL.search(text):
        return None
    if re.fullmatch(r"(?:全部素材|素材)?(?:仅作背景|作为虚化背景|只做装饰|仅作出处|无需阅读)", text):
        return {"decision": "skip", "reason": "当前素材无需阅读"}
    # Group assets are candidates, not evidence that each shot uses them.
    if not single or len(context["materials"]) != 1:
        return None
    background = rf"(?:^|[，,。]){re.escape(name)}(?:仅作背景|作为虚化背景|只做装饰|仅作出处)(?:$|[，,。])"
    if name and re.search(background, text) and not re.search("但|再|放大|推近|特写|读清|看清|聚焦", text):
        return {"decision": "skip", "reason": "指定素材仅作背景或装饰"}
    if row["condition"] or row["exception"]:
        return None
    desired = row["desired"].strip(" 。！!")
    if text == desired and re.fullmatch(r"(?:请)?放大\w{1,24}", text):
        return {"decision": "apply", "reason": "单镜头指令与无附加条件的偏好完全一致"}
    # Require both the exact field and an explicit request to zoom it.
    if name and re.fullmatch(r"放大\w{1,24}", desired) and not re.search("不|禁|别|但|仅|只", text):
        field = re.escape(desired.removeprefix("放大"))
        target = rf"{re.escape(name)}(?:里的|上的|的)?{field}"
        if re.fullmatch(rf"(?:请)?放大{target}|(?:请)?(?:对|将|把){target}(?:进行)?(?:局部)?放大", text):
            return {"decision": "apply", "reason": "当前指令明确要求放大同一素材字段"}
    return None


def prefilter(request, single):
    local, pending = {}, []
    for case in request["cases"]:
        candidates = []
        for row in case["candidate_memories"]:
            decision = local_decision(row, case, single)
            if decision:
                local[row["candidate_id"]] = dict(decision, source="local")
            else:
                candidates.append(row)
        if candidates:
            pending.append(dict(case, candidate_memories=candidates))
    return local, dict(request, cases=pending)


def read(w, ref):
    if not hasattr(w, "store"):
        return None
    with w.store.tx(False) as c:
        row = c.execute("SELECT body FROM v43_memory_routes WHERE scope=? AND ref=?", (w.scope, ref)).fetchone()
    return json.loads(row[0]) if row else None


def write(w, ref, data, task=None, *, insert=False):
    if not hasattr(w, "store"):
        return
    with w.store.tx() as c:
        if (task is not None and getattr(w, "lease", None)
                and (not work_queue.owns(c, w, task.attempt_id) or not work_queue.current(w._load(c), task))):
            raise work_queue.Superseded()
        if insert:
            c.execute("INSERT INTO v43_memory_routes VALUES(?,?,?,?)",
                      (w.scope, ref, datetime.now(UTC).isoformat(), dump(data)))
        else:
            c.execute("UPDATE v43_memory_routes SET body=? WHERE scope=? AND ref=?",
                      (dump(data), w.scope, ref))


def resolve(w, ref, entries, project, cases, *, propose=None, task=None, parent=None,
            policy=None, cfg=None, owner=None, embedder=None):
    """Capture before the call. An interrupted call is never blindly repeated."""
    previous = read(w, ref)
    original = read(w, parent) if parent else None
    policy = (previous or original or {}).get("schema", policy or POLICY)
    frozen = previous or original
    if frozen and not any("tier" in r for r in frozen.get("matched_catalog", [])):
        # A resumed pre-tier attempt fingerprints the original row schema.
        entries = [{k:v for k,v in r.items() if k != "tier"} for r in entries]
    injecting = policy in (DIRECT, HYBRID, INDEX)
    # Keep old fingerprints and budgets for frozen attempts. New batches share
    # the total byte cap across categories, without the old 720-byte sublimit.
    options = ({"max_soft_rules": 10, "soft_budget_bytes": 2400} if policy == "memory-router.v3"
               else {"legacy_policy": True})
    if injecting:
        # Parts are descriptive signals, never permission boundaries. Direct
        # sends all eligible preferences. Hybrid bounds ordinary rows by top K.
        options = {"budgeted": False}
        propose = None

    def context(sid, votes=None):
        match = dict(cases[sid]["match"])
        if injecting:
            match.pop("topics", None)
        return memory.resolve_context(entries, project, capture=True, route_decisions=votes,
                                      **options, **match)

    baseline = {sid: context(sid) for sid in cases}
    request, index = request_for(cases, baseline)
    matched = {memory.rule_key(row) for ctx in baseline.values() for row in ctx["scope_matches"]}
    catalog = [{k: r[k] for k in ("id", "version", "target", "scope", "selector", "filters", "routing", "topics", "tier",
                                  "condition", "desired", "exception", "problem") if k in r}
               | {"evidence_count": r.get("evidence_count", len(r.get("evidence") or ()))}
               for r in entries if memory.rule_key(r) in matched]
    fingerprint = memory.token([policy, project, cases, baseline, catalog])
    if previous and previous["fingerprint"] != fingerprint:
        raise ValueError("memory route inputs changed within attempt")
    if previous and previous["status"] != "pending":
        return previous["actual"]

    local, pending = prefilter(request, len(cases) == 1) if injecting or policy in ("memory-router.v3", "memory-router.v2") else ({}, request)
    remaining = {k: v for k, v in index.items() if k not in local}
    data = {"schema": policy, "stage": "shot" if task else "segment", "fingerprint": fingerprint,
            "local_ids": list(local), "model_candidate_ids": list(remaining) if propose and not parent else [],
            "project": project, "matched_catalog": catalog,
            "group": getattr(task, "group_id", None), "plan_revision": getattr(task, "plan_revision_id", None),
            "input_digest": getattr(task, "input_digest", None), "cases": cases, "request": request,
            "baseline": baseline, "status": "pending"}
    if previous:
        data["model_candidate_ids"] = previous.get("model_candidate_ids", [])
    else:
        write(w, ref, data, task, insert=True)
    decisions, runtime = {}, {}
    status, error, latency, response_bytes = "no_candidates", None, None, None
    if parent:
        # A repair can only use the original route and never incurs another inference.
        if original and original["fingerprint"] == fingerprint and original["status"] != "pending":
            data.update(status="inherited", parent=parent, actual=original["actual"],
                        decisions=original.get("decisions", {}))
            write(w, ref, data, task)
            return data["actual"]
        if original:
            from .repair import RepairStopped
            raise RepairStopped("memory_context_changed")
        status = "legacy_repair"
    elif injecting:
        # An interrupted remote embedding call has unknown outcome. Resume with
        # local channels only and preserve the recorded selection for repairs.
        if previous and policy == HYBRID:
            cfg = cfg.model_copy(update={"embed_api_key": ""})
            embedder = None
            error = "interrupted_retrieval"
        started = monotonic()
        decisions, data["retrieval"] = inject(index, cases, local, policy, cfg, owner, embedder)
        status = {DIRECT:"direct", HYBRID:"hybrid", INDEX:"index"}[policy]
        data["selection_ms"] = round((monotonic() - started) * 1000)
        local = {}
    elif local and not remaining:
        status = "local"
    elif previous:
        status = "fallback"
        error = "interrupted_route"
    elif remaining and propose is None:
        status = "legacy"
    elif remaining:
        started = monotonic()
        try:
            response = propose(pending)
            if isinstance(response, dict) and isinstance(response.get("runtime"), dict):
                runtime = response["runtime"]
                response = {k: v for k, v in response.items() if k != "runtime"}
            response_bytes = len(dump(response).encode())
            decisions = validate(response, remaining)
            status = "semantic"
        except work_queue.Superseded:
            raise
        except Exception as exc:  # noqa: BLE001 - auxiliary judgment must not block the production agent
            status, error = "fallback", type(exc).__name__
        latency = round((monotonic() - started) * 1000)

    decisions.update(local)
    selected = {sid: {} for sid in cases}
    for key, (sid, row) in index.items():
        decision = decisions.get(key, {})
        hard = guard(row, cases[sid]["context"])
        if (row.get("routing") == "material_focus" and not decision.get("source")
                and (status == "fallback" or decision.get("decision") == "uncertain")):
            decision = dict(decision, decision="skip", source="fallback",
                            model_decision=decision.get("decision"), reason="证据不足，跳过素材偏好")
        if hard and key not in local:
            decision = dict(decision)
            if "decision" in decision:
                decision.setdefault("model_decision", decision["decision"])
            decision.update(decision="skip", guard=hard, reason="当前指令明确禁止此操作")
        if decision:
            decisions[key] = decision
            selected[sid][memory.rule_key(row)] = decision
    actual = {sid: context(sid, selected[sid]) for sid in cases}
    if injecting:
        for sid, item in actual.items():
            item["selection_mode"] = status
            if data.get("retrieval", {}).get(sid, {}).get("vector_error"):
                item["vector_unavailable"] = True
            item["digest"] = memory.token({k:v for k,v in item.items() if k != "digest"})
    data.update(status=status, error=error, decisions=decisions, actual=actual, latency_ms=latency,
                input_bytes=len(dump(pending).encode()) if latency is not None else 0, response_bytes=response_bytes,
                model=runtime.get("model"), runtime=runtime)
    write(w, ref, data, task)
    return actual
