"""M7 command boundary and single-worker runtime for fixed workflows."""

import json
from dataclasses import dataclass
from math import isfinite
from queue import Empty, Queue
from threading import Thread
from time import monotonic, time

from perihelion.motion.schemas import Render

from .models import (
    AgentState,
    Budget,
    Candidate,
    RunCommand,
    RunCreate,
    ToolCall,
    ToolResult,
    VersionedRef,
)
from .planning import compile_template, resolve, verify_patch
from .ports import Ports, Simulation, reply, verify_render
from .store import Conflict, Snapshot, Store, confined, digest, dump, uid

TERMINAL = {"cancelled", "exported"}
TRANSITIONS = {
    "planning": {"rendering", "repairing", "checking", "accepted"},
    "rendering": {"checking", "planning"},
    "checking": {"planning", "preview_ready", "accepted", "exported", "repairing"},
    "repairing": {"planning", "checking"},
    "awaiting_review": {"planning", "repairing"},
    "blocked": {"planning", "repairing"},
    "preview_ready": {"planning", "rendering", "repairing"},
    "accepted": {"planning", "rendering", "repairing"},
}


def move(s, status, reason=None):
    if s.status in TERMINAL or (
        s.status != status
        and status not in TRANSITIONS[s.status]
        and status not in {"blocked", "awaiting_review", "cancelled"}
    ):
        raise ValueError(f"illegal transition {s.status} -> {status}")
    s.status = status
    s.wait_reason = reason


def actions(x):
    s = x.state
    if s.status in TERMINAL:
        return []
    ops = ["cancel"]
    if s.latest_success and s.latest_success.revision == s.revision:
        ops.append("feedback")
    if x.last_unknown:
        return ops
    if not x.work or x.work["op"] in ("preflight", "preview"):
        ops += ["edit", "restore"]
    if x.work:
        return ops
    if s.status == "awaiting_review" and x.candidates:
        ops.append("confirm_asset")
    if s.status in {"blocked", "awaiting_review"}:
        if x.pending and not x.candidates and s.wait_reason != "ASSET_PENDING":
            ops.append("resume")
        return ops
    ops += ["preflight", "preview"]
    if s.status == "preview_ready" and s.execution == "live":
        ops.append("select_preview")
        if s.selected:
            ops.append("approve")
    if s.status == "accepted":
        ops.append("export")
    return ops


@dataclass(frozen=True)
class Limits:
    timeout_ms: int = 60000
    elapsed_ms: int = 600000
    tokens: int | None = None
    cost_usd: float | None = None
    retries: int = 1
    repairs: int = 2

    def __post_init__(self):
        if (
            self.timeout_ms <= 0
            or min(self.elapsed_ms, self.retries, self.repairs) < 0
            or any(
                v is not None and (not isfinite(v) or v < 0) for v in (self.tokens, self.cost_usd)
            )
        ):
            raise ValueError("invalid budget")

    def exhausted(self, b):
        return b.elapsed_ms >= self.elapsed_ms or any(
            limit is not None and (val or 0) >= limit
            for val, limit in ((b.tokens, self.tokens), (b.cost_usd, self.cost_usd))
        )


def merge_usage(b, u, elapsed):
    b.elapsed_ms += max(elapsed, u.elapsed_ms)
    for key in ("tokens", "cost_usd"):
        val = getattr(u, key)
        if val is not None:
            setattr(b, key, (getattr(b, key) or 0) + val)


def drawing(plan):
    return {k: v for k, v in plan.items() if k not in ("status", "issues")}


class Runtime:
    def __init__(self, root, *, mock=None, live=None, limits=Limits()):
        self.store = Store(root)
        self.ports = {"mock": mock or Simulation(self.store).ports(), "live": live or Ports()}
        self.limits = limits

    def _validate(self, plan, mode):
        if plan["schema_version"] == "motion.v1":
            Render.model_validate(plan, strict=True)
        elif plan["schema_version"] == "motion.v2" and self.ports[mode].validate_plan:
            self.ports[mode].validate_plan(plan)
        else:
            raise ValueError("unsupported motion schema")

    def _register(self, c, data, mode, owner=None):
        if mode not in self.ports:
            raise ValueError("invalid execution")
        p = json.loads(data)
        self._validate(p, mode)
        key = (p["project_id"], p["group_id"], p["revision"], mode)
        c.execute("INSERT OR IGNORE INTO plans VALUES(?,?,?,?,?)", (*key, digest(data)))
        if c.execute(
            "SELECT sha FROM plans WHERE project=? AND grp=? AND revision=? AND mode=?", key
        ).fetchone()[0] != digest(data):
            raise ValueError("immutable revision")
        return self.store.put(c, key[0], mode, "plan", data, key[2], owner)

    def register_plan(self, project_root, relative, execution="mock"):
        """Trusted host only. The HTTP API never accepts paths."""
        data = confined(project_root, relative).read_bytes()
        with self.store.tx() as c:
            return self._register(c, data, execution)

    def _plan(self, c, s):
        ref, data = self.store.read(c, s, s.plan_ref.artifact_id, s.revision)
        p = json.loads(data)
        if ref != s.plan_ref or any(
            p[k] != getattr(s, k)
            for k in ("project_id", "group_id", "source_revision", "intent_run_id", "revision")
        ):
            raise ValueError("plan identity mismatch")
        return p

    def get(self, run):
        return self.store.get(run).state

    def _save(self, c, x):
        self.store.save(c, x, actions(x))

    def _replay(self, c, scope, cmd):
        row = c.execute(
            "SELECT * FROM commands WHERE scope=? AND id=?", (scope, cmd.command_id)
        ).fetchone()
        if row:
            old = AgentState.model_validate_json(row["response"])
            if row["fingerprint"] != digest(dump(cmd.model_dump()).encode()):
                raise Conflict(self.store.load(c, old.run_id).state, "command_id reused")
            return old

    def _record(self, c, scope, cmd, s):
        c.execute(
            "INSERT INTO commands VALUES(?,?,?,?)",
            (scope, cmd.command_id, digest(dump(cmd.model_dump()).encode()), s.model_dump_json()),
        )
        return s

    def create(self, body):
        cmd = RunCreate.model_validate(body)
        scope = "create:" + cmd.project_id
        with self.store.tx() as c:
            old = self._replay(c, scope, cmd)
            if old:
                return old
            self._plan(c, cmd)
            s = AgentState(
                **cmd.model_dump(exclude={"schema_version", "command_id"}),
                schema_version="agent_state.v1",
                run_id=uid(),
                status="planning",
                state_version=1,
                last_seq=0,
                step_id=None,
                attempt_id=None,
                wait_reason=None,
                next_actions=[],
                latest_success=None,
                selected=None,
                approved=None,
                exported=None,
                budget=Budget(
                    elapsed_ms=0,
                    tokens=None,
                    cost_usd=None,
                    repairs_used=0,
                    transport_retries_used=0,
                ),
            )
            x = Snapshot(state=s)
            x.state.state_version = 0
            self.store.emit(c, x.state, "run_created", "user", plan_ref=s.plan_ref.model_dump())
            self._save(c, x)
            return self._record(c, scope, cmd, x.state)

    def _queue(self, c, x, ops, payload):
        """Install a fixed sequence. Planner policy is deliberately outside this module."""
        s = x.state
        version = x.graph.plan_version + 1 if x.graph else 1
        x.graph = compile_template(ops, payload, s, version)
        x.work = {"op": ops[0], "payload": payload, "retry": 0, "task": "0"}
        x.pending = None
        s.step_id = s.attempt_id = None
        move(s, "planning")
        self.store.emit(c, s, "execution_queued", graph=x.graph.model_dump())

    def command(self, run, body):
        cmd = RunCommand.model_validate(body)
        op, p = cmd.op, cmd.payload
        with self.store.tx() as c:
            old = self._replay(c, run, cmd)
            if old:
                return old
            x = self.store.load(c, run)
            s = x.state
            if (cmd.expected_state_version, cmd.expected_revision) != (s.state_version, s.revision):
                raise Conflict(s)
            if op not in actions(x):
                raise Conflict(s, "action unavailable")
            if op == "cancel":
                move(s, "cancelled")
                x.work = x.pending = None
                if x.graph:
                    for task in x.graph.tasks:
                        if task.status not in {"succeeded", "cancelled"}:
                            task.status = "cancelled"
                self.store.emit(c, s, "run_cancelled", "user")
            elif op == "feedback":
                if p["revision"] != s.revision:
                    raise Conflict(s)
                ref, _ = self.store.read(c, s, p["artifact_id"], s.revision)
                if ref.kind != "preview":
                    raise ValueError("feedback requires a preview")
                self._check_ids(self._plan(c, s), p)
                row = c.execute(
                    "SELECT body FROM feedback WHERE run=? AND id=?", (run, p["feedback_id"])
                ).fetchone()
                if row:
                    if row[0] != dump(p):
                        raise Conflict(s, "feedback_id reused")
                    return self._record(c, run, cmd, s)
                c.execute("INSERT INTO feedback VALUES(?,?,?)", (run, p["feedback_id"], dump(p)))
                self.store.emit(
                    c,
                    s,
                    "feedback_recorded",
                    "user",
                    **{k: v for k, v in p.items() if k not in ("instruction", "reason")},
                )
            elif op == "select_preview":
                ref, _ = self.store.read(c, s, p["artifact_id"], s.revision)
                if ref.artifact_id not in x.checked_previews or ref.kind != "preview":
                    raise ValueError("unchecked preview")
                s.selected = VersionedRef(ref=ref, revision=s.revision)
                x.frozen = x.checked_previews[ref.artifact_id]
                self.store.emit(c, s, "preview_selected", "user", ref=ref.model_dump())
            elif op == "resume":
                # Only explicitly recoverable infrastructure waits have a pending operation.
                if not x.pending or self.limits.exhausted(s.budget):
                    raise Conflict(s)
                if s.wait_reason == "NOT_SUBMITTED":
                    if x.pending["retry"] >= self.limits.retries:
                        raise Conflict(s, "retry budget exhausted")
                    x.work, x.pending = x.pending, None
                    x.work["retry"] += 1
                    s.budget.transport_retries_used += 1
                    s.attempt_id = None
                    task = x.graph.tasks[int(x.work["task"])]
                    x.graph.change(task.task_id, "pending")
                    move(s, "planning")
                    self.store.emit(c, s, "retry_requested", "user")
                else:
                    remaining = [t.kind for t in x.graph.tasks[int(x.pending["task"]) :]]
                    self._queue(c, x, remaining, x.pending["payload"])
            else:
                plan = self._plan(c, s)
                if op == "edit":
                    self._check_ids(plan, p)
                if op == "confirm_asset":
                    if p not in x.candidates:
                        raise ValueError("unshown candidate")
                    c.execute("INSERT INTO confirmations VALUES(?,?,?)", (run, s.revision, dump(p)))
                    self.store.emit(c, s, "asset_confirmed", "user", **p)
                if op == "approve":
                    if (
                        p["artifact_id"] != s.selected.ref.artifact_id
                        or p["plan_sha256"] != s.plan_ref.sha256
                    ):
                        raise Conflict(s, "selection changed")
                    self.store.read(c, s, p["artifact_id"], s.revision)
                if op in ("preview", "export") and (
                    plan["issues"] or plan["status"] == "needs_review"
                ):
                    raise ValueError("preflight only")
                if op == "export" and not s.approved:
                    raise Conflict(s)
                x.original_status = (
                    s.status if s.status not in {"awaiting_review", "blocked"} else "planning"
                )
                x.candidates = []
                if op in {"preview", "preflight"}:
                    x.preview_size = p if op == "preview" else None
                self._queue(c, x, ["preflight", "preview"] if op == "preview" else [op], p)
            self._save(c, x)
            return self._record(c, run, cmd, s)

    @staticmethod
    def _check_ids(plan, p):
        if set(p["action_ids"]) - {a["action_id"] for a in plan["actions"]}:
            raise ValueError("unknown action")

    def _pause(self, c, x, reason, review=False, recover=False):
        s = x.state
        if x.graph and x.work:
            task = x.graph.tasks[int(x.work["task"])]
            if task.status == "running":
                task.status = "waiting" if review else "failed"
        x.pending = x.work if recover else None
        x.work = None
        move(s, "awaiting_review" if review else "blocked", reason)
        self.store.emit(c, s, "review_requested" if review else "run_blocked", reason=reason)

    def _claim(self, run, expected_pool=None):
        with self.store.tx() as c:
            x = self.store.load(c, run)
            s, w = x.state, x.work
            if not w or s.attempt_id:
                return None
            if self.limits.exhausted(s.budget):
                self._pause(c, x, "BUDGET", recover=True)
                self._save(c, x)
                return None
            op = w["op"]
            spec = resolve(op, w["payload"], s)
            if expected_pool and expected_pool != spec.pool:
                return None
            port = spec.port
            plan = self._plan(c, s)
            if op in {"preview", "export"} and (plan["issues"] or plan["status"] == "needs_review"):
                self._pause(c, x, "REVIEW_REQUIRED", review=True)
                self._save(c, x)
                return None
            step = s.step_id or uid()
            attempt = uid()
            args = w["payload"]
            if port == "Renderer.render":
                ref = s.approved.ref if op == "export" else s.plan_ref
                if op == "export":
                    _, data = self.store.read(c, s, ref.artifact_id, s.revision)
                    approved = json.loads(data)
                    if (
                        approved["status"] != "approved"
                        or approved["issues"]
                        or drawing(approved) != drawing(plan)
                    ):
                        raise ValueError("approval drift")
                args = dict(
                    **args,
                    mode=op,
                    plan_ref=ref.model_dump(),
                    run_id=run,
                    attempt_id=attempt,
                    output_dir=f"{s.execution}/{attempt}",
                    style_ref=None,
                    project_ref=None,
                    snapshot_ref=None,
                )
                move(s, "rendering")
            elif port == "Planner.apply":
                args = {
                    "expected": s.revision,
                    "op": "edit" if op == "repair" else op,
                    "payload": args,
                    "plan": plan,
                }
                move(s, "repairing" if op != "approve" else "planning")
            s.step_id, s.attempt_id = step, attempt
            task = x.graph.tasks[int(w["task"])]
            if task.status != "running":
                x.graph.change(w["task"], "running", step)
            call = ToolCall(
                schema_version="tool_call.v1",
                run_id=run,
                step_id=step,
                attempt_id=attempt,
                idempotency_key=f"{run}:{step}",
                tool=port,
                revision=s.revision,
                timeout_ms=min(
                    spec.timeout_ms,
                    self.limits.timeout_ms,
                    self.limits.elapsed_ms - s.budget.elapsed_ms,
                ),
                input=args,
            )
            c.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,NULL)",
                (attempt, run, step, time() + call.timeout_ms / 1000, call.model_dump_json()),
            )
            self.store.emit(
                c,
                s,
                "tool_started",
                "tool",
                tool=port,
                task_id=task.task_id,
                input_digest=digest(dump(args).encode()),
            )
            self._save(c, x)
            return s, call, plan

    def _execute(self, s, call, plan, *, observed=None):
        ports = self.ports[s.execution]
        target, method = call.tool.split(".")
        adapter = getattr(ports, target.lower())
        if adapter is None or s.execution == "live" and isinstance(adapter, Simulation):
            return reply(call, "blocked", code="UNAVAILABLE"), {}, None
        with self.store.tx(False) as c:
            x = self.store.load(c, s.run_id)
        if (
            observed is not None
            and x.last_unknown == call.attempt_id
            and x.state.status == "blocked"
        ):
            x.work = x.pending
        if x.state.attempt_id != call.attempt_id or not x.work:
            return reply(call, "blocked", code="SUPERSEDED"), {}, None
        op = x.work["op"]
        frozen = None
        if s.execution == "live":
            if not ports.dependencies:
                return reply(call, "blocked", code="SOURCE_UNVERIFIED"), {}, None
            deps = ports.dependencies(s, plan)
            if (
                not isinstance(deps, dict)
                or not {"style", "components", "assets", "base", "captions"} <= deps.keys()
            ):
                return reply(call, "blocked", code="SOURCE_UNVERIFIED"), {}, None
            frozen = digest(dump([drawing(plan), deps]).encode())
            if op in {"approve", "export"} and (
                not x.frozen or x.frozen != frozen or not ports.approval_verified
            ):
                return reply(call, "blocked", code="APPROVAL_REQUIRED"), {}, None
            if op == "export" and not ports.approval_verified(s, s.approved.ref):
                return reply(call, "blocked", code="APPROVAL_REQUIRED"), {}, None
        try:
            if observed is None:
                if frozen:
                    with self.store.tx() as c:
                        latest = self.store.load(c, s.run_id)
                        if not latest.work or latest.state.attempt_id != call.attempt_id:
                            return reply(call, "blocked", code="SUPERSEDED"), {}, None
                        c.execute("INSERT INTO dependencies VALUES(?,?)", (call.attempt_id, frozen))
                raw = getattr(adapter, method)(call.model_copy(deep=True))
            else:
                raw = observed
                if frozen:
                    with self.store.tx(False) as c:
                        row = c.execute(
                            "SELECT fingerprint FROM dependencies WHERE attempt=?",
                            (call.attempt_id,),
                        ).fetchone()
                    if not row or row[0] != frozen:
                        return reply(call, "blocked", code="DEPENDENCY_DRIFT"), {}, None
        except Exception:  # noqa: BLE001 -- untrusted port boundary
            return reply(call, "unknown", code="UNCONFIRMED"), {}, None
        try:
            result = ToolResult.model_validate(raw)
            if (result.run_id, result.step_id, result.attempt_id) != (
                s.run_id,
                call.step_id,
                call.attempt_id,
            ):
                raise ValueError("wrong attempt")
        except ValueError:
            return (
                reply(
                    call,
                    "unknown" if target in ("Planner", "Component") else "failed",
                    code="INVALID_RESPONSE",
                ),
                {},
                None,
            )
        files = {}
        if observed is None and target == "Renderer" and result.status == "ok":
            with self.store.tx() as c:
                latest = self.store.load(c, s.run_id)
                if latest.work and latest.state.attempt_id == call.attempt_id:
                    move(latest.state, "checking")
                    self.store.emit(c, latest.state, "checking_started", mode=op)
                    self._save(c, latest)
                else:
                    return result, {}, None
        if (
            target == "Renderer"
            and result.status != "unknown"
            and (result.status == "ok" or result.output)
        ):
            try:
                receipt, files = verify_render(call, plan, result.output, self.store.root)
                if receipt.status != result.status:
                    raise ValueError("status mismatch")
                if s.execution == "live" and files and ports.dependencies(s, plan) != deps:
                    raise ValueError("dependency drift")
            except Exception:  # noqa: BLE001 -- untrusted port boundary
                result.status = "failed"
                result.error = reply(call, "failed", code="OUTPUT_INVALID").error
                files = {}
        if result.status == "ok" and op == "approve":
            try:
                approved = result.output["plan"]
                self._validate(approved, s.execution)
                if (
                    approved["status"] != "approved"
                    or approved["issues"]
                    or drawing(approved) != drawing(plan)
                ):
                    raise ValueError("drawing changed")
                if (
                    not ports.approval_verified(s, result.output)
                    or ports.dependencies(s, plan) != deps
                ):
                    raise ValueError("no approval")
            except Exception:  # noqa: BLE001 -- untrusted port boundary
                return reply(call, "blocked", code="APPROVAL_REQUIRED"), {}, None
        return result, files, frozen

    def _failure(self, c, x, call, result):
        s = x.state
        code = result.error.code if result.error else "TOOL_FAILED"
        if result.status == "unknown":
            x.last_unknown = call.attempt_id
            self._pause(c, x, "UNKNOWN_OUTCOME", recover=True)
            return
        diagnostics = (
            result.output.get("diagnostics", [])
            if code != "OUTPUT_INVALID" and call.tool == "Renderer.render"
            else []
        )
        routes = {d["route"] for d in diagnostics}
        if routes:
            code = diagnostics[0]["code"]
        sig = digest(
            dump(
                [
                    call.tool,
                    code,
                    x.work["op"],
                    x.work["payload"],
                    digest(dump(drawing(self._plan(c, s)) | {"revision": 0}).encode()),
                    [(d["action_id"], d["asset_id"]) for d in diagnostics],
                ]
            ).encode()
        )
        repeated = sig == x.last_failure
        x.last_failure = sig
        if (
            "review" in routes
            or (
                result.error
                and result.error.code in {"LOCK_CONFLICT", "APPROVAL_REQUIRED", "AMBIGUOUS_EDIT"}
            )
            or code in {"LOCK_CONFLICT", "APPROVAL_REQUIRED", "AMBIGUOUS_EDIT"}
            or any(d["code"] in {"LOCK_CONFLICT", "APPROVAL_REQUIRED"} for d in diagnostics)
        ):
            s.approved = None
            s.selected = None
            self._pause(c, x, "REVIEW_REQUIRED", review=True)
        elif routes - {"asset", "planner", "component", "renderer"}:
            self._pause(c, x, "UNKNOWN_ROUTE")
        elif code == "ASSET_PENDING" and call.tool == "Asset.search":
            self._pause(c, x, "ASSET_PENDING", recover=True)
        elif repeated:
            self._pause(c, x, "REPEATED_FAILURE")
        elif "asset" in routes:
            x.candidates = []
            self._queue(
                c,
                x,
                ["search"],
                {"asset_ids": [d["asset_id"] for d in diagnostics if d["route"] == "asset"]},
            )
        elif "component" in routes:
            self._pause(c, x, "COMPONENT_REQUIRED")
        elif "planner" in routes:
            self._pause(c, x, "REVISION_REQUIRED", review=True)
        elif (
            result.status == "failed"
            and result.error
            and result.error.retryable
            and x.work["retry"] < self.limits.retries
        ):
            s.budget.transport_retries_used += 1
            x.work["retry"] += 1
            s.attempt_id = None
            move(s, "planning")
        else:
            self._pause(
                c,
                x,
                "TOOL_BLOCKED" if result.status == "blocked" else "TOOL_FAILED",
                recover=code in {"UNAVAILABLE", "SOURCE_UNVERIFIED"},
            )

    def _success(self, c, x, call, result, files, frozen):
        s, w = x.state, x.work
        op = w["op"]
        plan = self._plan(c, s)
        x.graph.change(w["task"], "succeeded")
        if op == "component":
            if result.output.get("request_id") != w["payload"]["request_id"]:
                raise ValueError("component acknowledgment mismatch")
            self.store.emit(c, s, "component_requested", request_id=w["payload"]["request_id"])
            self._pause(c, x, "COMPONENT_ACCEPTANCE_REQUIRED")
            return
        if op == "search":
            if not isinstance(result.output.get("candidates"), list):
                raise ValueError("invalid candidate list")
            x.candidates = [
                Candidate.model_validate(item).model_dump() for item in result.output["candidates"]
            ]
            if len({i["candidate_set_id"] for i in x.candidates}) > 1 or len(
                {i["asset_id"] for i in x.candidates}
            ) != len(x.candidates):
                raise ValueError("conflicting candidates")
            if not x.candidates:
                self._pause(c, x, "NO_CANDIDATES")
                return
            self.store.emit(c, s, "candidates_presented", items=x.candidates)
            self._pause(c, x, "asset_confirmation", review=True)
            return
        if op in {"edit", "restore", "confirm_asset", "repair"}:
            new = result.output["plan"]
            if (
                any(
                    new[k] != plan[k]
                    for k in ("group_id", "project_id", "source_revision", "intent_run_id", "locks")
                )
                or new["revision"] <= s.revision
                or new["status"] == "approved"
            ):
                raise ValueError("invalid new revision")
            if op == "repair":
                verify_patch(plan, new, w["payload"])
            old = s.plan_ref
            ref = self._register(c, dump(new).encode(), s.execution, s.run_id)
            s.plan_ref = ref
            s.revision = new["revision"]
            s.selected = s.approved = None
            x.frozen = None
            x.checked_previews.clear()
            x.candidates = []
            if op != "repair":
                x.last_failure = None
            self.store.emit(
                c,
                s,
                "revision_created",
                parent_revision=call.revision,
                before=old.model_dump(),
                after=ref.model_dump(),
                action_ids=w["payload"].get("action_ids", []),
                reason=op,
            )
            move(s, "planning")
            if (
                op in {"confirm_asset", "repair"}
                and x.preview_size
                and new["status"] == "proposed"
                and not new["issues"]
            ):
                x.original_status = "planning"
                self._queue(c, x, ["preflight", "preview"], x.preview_size)
                return
        elif op == "approve":
            ref = self.store.put(
                c,
                s.project_id,
                s.execution,
                "approved",
                dump(result.output["plan"]).encode(),
                s.revision,
                s.run_id,
            )
            s.approved = VersionedRef(ref=ref, revision=s.revision)
            move(s, "accepted")
            self.store.emit(c, s, "plan_approved", "user", approved=s.approved.model_dump())
        else:
            refs = {
                k: self.store.put(c, s.project_id, s.execution, k, data, s.revision, s.run_id)
                for k, data in files.items()
            }
            if op == "preflight":
                ready = x.graph.ready()
                if ready:
                    s.step_id = s.attempt_id = None
                    x.work = {
                        "op": ready[0].kind,
                        "payload": w["payload"],
                        "task": ready[0].task_id,
                        "retry": 0,
                    }
                    move(s, "planning")
                    return
                move(s, x.original_status)
            elif op == "preview":
                x.last_failure = None
                s.latest_success = VersionedRef(ref=refs["preview"], revision=s.revision)
                s.selected = s.approved = None
                x.frozen = frozen
                if frozen:
                    x.checked_previews[refs["preview"].artifact_id] = frozen
                move(s, "preview_ready")
                self.store.emit(
                    c,
                    s,
                    "preview_ready",
                    ref=refs["preview"].model_dump(),
                    manifest_ref=refs["manifest"].model_dump(),
                    snapshot_ref=refs["snapshot"].model_dump(),
                )
            else:
                s.exported = VersionedRef(ref=refs["export"], revision=s.revision)
                move(s, "exported")
                self.store.emit(
                    c,
                    s,
                    "export_verified",
                    scope="group",
                    manifest_ref=refs["manifest"].model_dump(),
                    revisions=[s.revision],
                    ref=refs["export"].model_dump(),
                )
        x.work = None
        s.step_id = s.attempt_id = None

    def _finish(self, call, result, files, frozen, elapsed):
        with self.store.tx() as c:
            x = self.store.load(c, call.run_id)
            s = x.state
            changed = c.execute(
                "UPDATE attempts SET response=? WHERE id=? AND response IS NULL",
                (result.model_dump_json(), call.attempt_id),
            ).rowcount
            if (
                not changed
                or not x.work
                or (s.revision, s.step_id, s.attempt_id)
                != (call.revision, call.step_id, call.attempt_id)
            ):
                # Stale observations stay in the immutable attempt history.
                return s
            merge_usage(s.budget, result.usage, elapsed)
            if call.tool == "Renderer.render":
                move(s, "checking")
            if result.status == "ok":
                try:
                    self.store.emit(c, s, "tool_succeeded", "tool", tool=call.tool)
                    self._success(c, x, call, result, files, frozen)
                except (KeyError, ValueError, TypeError, LookupError, OSError):
                    # Roll back a partially applied observation before marking it blocked.
                    raise InvalidObservation from None
            else:
                self.store.emit(
                    c,
                    s,
                    "tool_blocked" if result.status == "blocked" else "tool_failed",
                    "tool",
                    tool=call.tool,
                    status=result.status,
                    code=result.error.code
                    if result.error and result.error.code.isidentifier()
                    else None,
                    routes=sorted(
                        {
                            d["route"]
                            for d in result.output.get("diagnostics", [])
                            if isinstance(d, dict)
                            and d.get("route")
                            in ("asset", "component", "planner", "renderer", "review")
                        }
                    )
                    if isinstance(result.output.get("diagnostics"), list)
                    else [],
                )
                self._failure(c, x, call, result)
            self._save(c, x)
            return s

    def tick(self, run, *, expected_pool=None):
        """Claim one step, release SQLite, call the port, then atomically commit."""
        claim = self._claim(run, expected_pool)
        if not claim:
            return self.get(run)
        s, call, plan = claim
        start = monotonic()
        results = Queue(maxsize=1)

        def invoke():
            try:
                results.put(self._execute(s, call, plan))
            except Exception:  # noqa: BLE001 -- untrusted port boundary
                results.put((reply(call, "unknown", code="UNCONFIRMED"), {}, None))

        # A timeout releases the worker but does not imply cancellation of an external write.
        Thread(target=invoke, daemon=True).start()
        try:
            result, files, frozen = results.get(timeout=call.timeout_ms / 1000)
        except Empty:
            result, files, frozen = reply(call, "unknown", code="DEADLINE_EXCEEDED"), {}, None
        elapsed = int((monotonic() - start) * 1000)
        if elapsed >= call.timeout_ms:
            result, files, frozen = reply(call, "unknown", code="DEADLINE_EXCEEDED"), {}, None
        try:
            return self._finish(call, result, files, frozen, elapsed)
        except InvalidObservation:
            bad = reply(
                call,
                "unknown" if call.tool in ("Planner.apply", "Component.request") else "failed",
                code="INVALID_RESPONSE",
            )
            return self._finish(call, bad, {}, None, elapsed)

    def drain(self, run, max_steps=16):
        for _ in range(max_steps):
            x = self.store.get(run)
            if not x.work or x.state.attempt_id:
                return x.state
            self.tick(run)
        return self.get(run)

    def reconcile_completed(self, run, lookup):
        """Recheck a trusted provider's completed result without executing its tool again."""
        with self.store.tx(False) as c:
            x = self.store.load(c, run)
            if not x.last_unknown or x.state.status != "blocked" or not x.pending:
                raise Conflict(x.state)
            row = c.execute(
                "SELECT request,response FROM attempts WHERE id=? AND run=?", (x.last_unknown, run)
            ).fetchone()
            call = ToolCall.model_validate_json(row["request"])
            plan = self._plan(c, x.state)
        observed = lookup(call.model_copy(deep=True))
        if observed is None:
            return self.get(run)
        observed = ToolResult.model_validate(observed)
        if row["response"]:
            previous = ToolResult.model_validate_json(row["response"])
            if previous.status != "unknown" and previous != observed:
                raise Conflict(x.state, "inconsistent provider result")
        result, files, frozen = self._execute(x.state, call, plan, observed=observed)
        if result.status != "ok":
            raise Conflict(x.state, "result not verified")
        with self.store.tx() as c:
            latest = self.store.load(c, run)
            state = latest.state
            current = c.execute(
                "SELECT response FROM attempts WHERE id=?", (call.attempt_id,)
            ).fetchone()
            if state.state_version != x.state.state_version or current[0] != row["response"]:
                raise Conflict(state)
            latest.work, latest.pending, latest.last_unknown = latest.pending, None, None
            task = latest.work["task"]
            latest.graph.change(task, "pending")
            latest.graph.change(task, "running", call.step_id)
            move(state, "planning")
            if call.tool == "Renderer.render":
                move(state, "rendering")
                move(state, "checking")
            elif call.tool == "Planner.apply" and latest.work["op"] != "approve":
                move(state, "repairing")
            c.execute(
                "INSERT INTO reconciled VALUES(?,?)", (call.attempt_id, result.model_dump_json())
            )
            merge_usage(state.budget, result.usage, 0)
            self.store.emit(c, state, "submission_reconciled", outcome="completed")
            self.store.emit(c, state, "tool_succeeded", "tool", tool=call.tool)
            self._success(c, latest, call, result, files, frozen)
            self._save(c, latest)
            return state

    def reconcile_unsubmitted(self, run, lookup):
        """Trusted provider must prove no side effect before a user may resume."""
        x = self.store.get(run)
        if not x.last_unknown or x.state.status != "blocked" or not x.pending:
            raise Conflict(x.state)
        with self.store.tx(False) as c:
            row = c.execute(
                "SELECT request,response FROM attempts WHERE id=?", (x.last_unknown,)
            ).fetchone()
        call = ToolCall.model_validate_json(row["request"])
        if row["response"] and ToolResult.model_validate_json(row["response"]).status != "unknown":
            raise Conflict(x.state, "result already received")
        if lookup(call) != "not_submitted":
            return x.state
        with self.store.tx() as c:
            latest = self.store.load(c, run)
            observed = c.execute(
                "SELECT response FROM attempts WHERE id=?", (x.last_unknown,)
            ).fetchone()
            if (
                latest.state.state_version != x.state.state_version
                or observed[0] != row["response"]
            ):
                raise Conflict(latest.state)
            x.last_unknown = None
            x.state.wait_reason = "NOT_SUBMITTED"
            self.store.emit(c, x.state, "submission_reconciled", outcome="not_submitted")
            self._save(c, x)
            return x.state

    def recover(self, run):
        """Expired lease alone is never proof that a request was not applied."""
        with self.store.tx() as c:
            x = self.store.load(c, run)
            s = x.state
            if x.work and s.attempt_id:
                row = c.execute(
                    "SELECT lease,response FROM attempts WHERE id=?", (s.attempt_id,)
                ).fetchone()
                if row and row["lease"] <= time() and row["response"] is None:
                    x.last_unknown = s.attempt_id
                    self._pause(c, x, "UNKNOWN_OUTCOME", recover=True)
                    self._save(c, x)
            return s


class InvalidObservation(Exception):
    pass
