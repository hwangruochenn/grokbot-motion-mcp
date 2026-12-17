"""Deterministic per-decision contexts. No model call and no implicit tool discovery."""

import json
import re
from dataclasses import dataclass
from typing import Literal

from .models import ID, MemoryRecord, Mode, Model, Nat, Pos
from .store import digest, dump

PROFILES = {
    "planning": ("capabilities", "memory", "history"),
    "repair": ("history", "capabilities", "memory"),
    "review": ("keyframes", "history", "memory"),
    "development": ("interfaces", "session", "capabilities", "history"),
}
Action = Literal[
    "ask_user",
    "suggest_edit",
    "inspect_component",
    "request_component",
    "search_asset",
    "review_output",
]


class Context(Model):
    run_id: ID
    execution: Mode
    project_id: ID
    group_id: ID
    revision: Nat
    state_version: Pos
    profile: Literal["planning", "repair", "review", "development"]
    goal: ID
    constraints: list[str]
    allowed_actions: list[Action]
    required: dict
    evidence: dict
    omitted: list[str]
    degraded: list[str]

    def audit(self):
        return {
            "profile": self.profile,
            "fingerprint": self.fingerprint(),
            "omitted": self.omitted,
            "degraded": self.degraded,
            "memory_ids": [m["memory_id"] for m in self.evidence.get("memory", [])],
            "action_ids": [a["action_id"] for a in self.required["actions"]],
        }

    def fingerprint(self):
        return digest(dump(self.model_dump()).encode())


def sanitized(value):
    if isinstance(value, dict):
        return {
            k: sanitized(v)
            for k, v in value.items()
            if not re.search(
                r"(?i)(token$|authorization|cookie|password|secret|api[_-]?key|path|output_dir|command_line)",
                k,
            )
        }
    if isinstance(value, list):
        return [sanitized(v) for v in value]
    if isinstance(value, str):
        return re.sub(
            r"(?i)(bearer\s+|[?&]token=|api[_-]?key\s*[:=]\s*)[^\s&]+", r"\1[redacted]", value
        )
    return value


@dataclass
class ContextBuilder:
    runtime: object
    # Conservative UTF-8 byte bound for text. Inject a tokenizer for exact model counts.
    measure: object = lambda text: len(text.encode("utf8"))

    def build(
        self,
        run,
        profile,
        goal,
        allowed_actions,
        *,
        constraints=(),
        target_ids=(),
        diagnostic=None,
        resources=None,
        load_details=None,
        detail_ids=(),
        previous_jobs=(),
        budget=8000,
        valid_memory=None,
    ):
        if profile not in PROFILES:
            raise ValueError("unknown profile")
        rt = self.runtime
        with rt.store.tx(False) as c:
            x = rt.store.load(c, run)
            s = x.state
            plan = rt._plan(c, s)
            rows = c.execute(
                "SELECT a.request,COALESCE(r.response,a.response) FROM attempts a LEFT JOIN reconciled r ON r.attempt=a.id WHERE a.run=? AND COALESCE(r.response,a.response) IS NOT NULL ORDER BY a.rowid DESC LIMIT 20",
                (run,),
            ).fetchall()
        if s.status in ("cancelled", "exported"):
            raise ValueError("terminal run")
        targets = set(target_ids)
        actions = [a for a in plan["actions"] if not targets or a["action_id"] in targets]
        if targets - {a["action_id"] for a in actions}:
            raise ValueError("unknown target")
        required = {
            "status": s.status,
            "plan_sha256": s.plan_ref.sha256,
            "locks": plan["locks"],
            "start_ms": plan["start_ms"],
            "end_ms": plan["end_ms"],
            "safe_rect": plan["safe_rect"],
            "entities": plan["entities"],
            "actions": actions,
            "budget": s.budget.model_dump(),
            "issues": plan["issues"],
            "diagnostic": diagnostic,
            "wait_reason": s.wait_reason,
            "next_actions": s.next_actions,
            "approval": s.approved is not None,
            "active_task": x.work["op"] if x.work else None,
            "execution_plan": x.graph.plan_id if x.graph else None,
        }
        ctx = Context(
            run_id=run,
            execution=s.execution,
            project_id=s.project_id,
            group_id=s.group_id,
            revision=s.revision,
            state_version=s.state_version,
            profile=profile,
            goal=sanitized(goal),
            constraints=sanitized(list(constraints)),
            allowed_actions=allowed_actions,
            required=sanitized(required),
            evidence={},
            omitted=[],
            degraded=[],
        )
        evidence = dict(resources or {})
        evidence["session"] = []
        if previous_jobs:
            if profile != "development":
                raise ValueError("continuation only for development")
            with rt.store.tx(False) as c:
                for job in previous_jobs:
                    row = c.execute(
                        "SELECT status,context,answer FROM agent_jobs WHERE id=? AND run=?",
                        (job, run),
                    ).fetchone()
                    if not row or row["status"] != "ok":
                        raise ValueError("unavailable job")
                    previous = Context.model_validate_json(row["context"])
                    if (
                        previous.profile != profile
                        or previous.revision != s.revision
                        or previous.state_version != s.state_version
                    ):
                        raise ValueError("stale job")
                    evidence["session"].append(
                        {"job_id": job, "goal": previous.goal, "advice": json.loads(row["answer"])}
                    )
        # Resolve only identifiers already advertised by the host, never arbitrary paths.
        if detail_ids:
            if not load_details:
                raise ValueError("no detail provider")
            for item_id in detail_ids:
                found = False
                for key in PROFILES[profile]:
                    if key not in {"capabilities", "interfaces", "keyframes"}:
                        continue
                    for summary in evidence.get(key, []):
                        if isinstance(summary, dict) and summary.get("id") == item_id:
                            evidence[key] = [
                                {"id": item_id, "detail": load_details(s, key, item_id)},
                                *evidence[key],
                            ]
                            found = True
                            break
                    if found:
                        break
                if not found:
                    raise ValueError("unknown resource")
        history = []

        for row in rows:
            call, result = json.loads(row[0]), json.loads(row[1])
            if call["revision"] != s.revision or not isinstance(
                result["output"].get("diagnostics", []), list
            ):
                continue
            error = result.get("error") or {}
            history.append(
                {
                    "step": call["step_id"],
                    "tool": call["tool"],
                    "status": result["status"],
                    "code": error.get("code"),
                    "diagnostics": result["output"].get("diagnostics", [])[:3],
                }
            )
        evidence["history"] = history[:5]
        evidence["memory"] = []
        provider = rt.ports[s.execution].memory
        if provider and "memory" in PROFILES[profile]:
            try:
                items = provider.retrieve(
                    {
                        "project_id": s.project_id,
                        "group_id": s.group_id,
                        "revision": s.revision,
                        "query": ctx.goal,
                        "limit": 3,
                    }
                )["items"]
                for raw in items[:3]:
                    m = MemoryRecord.model_validate(raw)
                    if (
                        m.status == "confirmed"
                        and m.evidence_event_ids
                        and (
                            m.project_id == s.project_id
                            or m.scope == "global"
                            and m.project_id is None
                        )
                        and valid_memory
                        and valid_memory(m, s)
                    ):
                        evidence["memory"].append(m.model_dump())
            except Exception:  # noqa: BLE001 -- optional memory provider
                ctx.degraded.append("memory_unavailable")
                evidence["memory"] = []

        def fits():
            return self.measure(dump(ctx.model_dump())) <= budget

        # Reserve space for omission metadata before fitting optional records.
        ctx.omitted = [k for k in PROFILES[profile] if evidence.get(k)]
        if not fits():
            raise ValueError("required context exceeds budget")
        for key in list(ctx.omitted):
            values = evidence[key]
            for v in values:
                ctx.evidence.setdefault(key, []).append(sanitized(v))
                if not fits():
                    ctx.evidence[key].pop()
                    if not ctx.evidence[key]:
                        del ctx.evidence[key]
                    break
            else:
                ctx.omitted.remove(key)
        return ctx
