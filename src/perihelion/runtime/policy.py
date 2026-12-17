"""One bounded decision for a paused group. Only the host chooses executable arguments."""

import asyncio
import json
from dataclasses import dataclass
from time import monotonic

from .agents import NotStarted
from .context import ContextBuilder
from .planning import ComponentRequest, local_patch
from .store import Conflict


@dataclass(frozen=True)
class ComponentResolver:
    # Trusted M6 inventory and M5 request factory. No arbitrary model-supplied code.
    lookup: object
    compose: object
    request: object

    def decide(self, plan, diagnostics):
        for check, reason in (
            (self.lookup, "COMPONENT_AVAILABLE"),
            (self.compose, "COMPOSITION_AVAILABLE"),
        ):
            found = check(plan, diagnostics)
            if found is True:
                return reason, None
            if found is not False:
                return "COMPONENT_UNVERIFIED", None
        req = ComponentRequest.model_validate(self.request(plan, diagnostics))
        if any(getattr(req, k) != plan[k] for k in ("project_id", "group_id", "revision")):
            raise ValueError("component request scope mismatch")
        return "component", req.model_dump()


@dataclass
class HybridPolicy:
    router: object = None
    valid_memory: object = None
    components: ComponentResolver | None = None

    async def advance(self, scheduler, run):
        rt = scheduler.rt
        with rt.store.tx(False) as c:
            x = rt.store.load(c, run)
            s = x.state
            if (
                x.work
                or x.last_unknown
                or s.wait_reason not in ("COMPONENT_REQUIRED", "REVISION_REQUIRED")
                or rt.limits.exhausted(s.budget)
            ):
                return False
            observation = c.execute(
                "SELECT response FROM attempts WHERE id=? AND run=?", (s.attempt_id, run)
            ).fetchone()
            if not observation or not observation[0]:
                return False
            diagnostics = json.loads(observation[0])["output"]["diagnostics"]
            plan = rt._plan(c, s)
        start = monotonic()
        audit = {}
        payload = None
        timeout = min(rt.limits.timeout_ms, rt.limits.elapsed_ms - s.budget.elapsed_ms) / 1000
        if s.wait_reason == "COMPONENT_REQUIRED":
            if not self.components:
                return False
            try:
                async with scheduler.slots["component"]:
                    decision, payload = await asyncio.wait_for(
                        asyncio.to_thread(self.components.decide, plan, diagnostics), timeout
                    )
            except Exception:  # noqa: BLE001 -- fail closed on untrusted resolver
                decision = "COMPONENT_UNVERIFIED"
        else:
            patch = local_patch(plan, diagnostics)
            if not patch or not self.router or not x.preview_size:
                return False
            if s.budget.repairs_used >= rt.limits.repairs:
                decision = "REPAIR_LIMIT"
            elif s.execution == "live" and (
                rt.limits.tokens is not None or rt.limits.cost_usd is not None
            ):
                # Neither CLI nor pull promises a provider-side spending cap.
                decision = "UNMETERED_AGENT"
            else:
                try:
                    ctx = ContextBuilder(rt).build(
                        run,
                        "repair",
                        "仅在回弹减半可以解决越界时建议修改，否则请求人工确认",
                        ["suggest_edit", "ask_user"],
                        target_ids=patch["action_ids"],
                        diagnostic=diagnostics[0],
                        valid_memory=self.valid_memory,
                    )
                    if ctx.state_version != s.state_version:
                        return False
                    audit = ctx.audit()
                    async with scheduler.slots["codex"]:
                        job = await self.router.submit(
                            ctx, f"repair:{s.state_version}:{s.attempt_id}"
                        )
                        adapter = self.router.mock if s.execution == "mock" else self.router.codex
                        task = getattr(adapter, "active", {}).get(job)
                        if task:
                            await asyncio.wait_for(task, timeout)
                        status = await self.router.get_status(job)
                        if status in ("queued", "running"):
                            return False
                        answer = await self.router.get_result(job)
                    if answer and answer.action == "suggest_edit":
                        decision, payload = "repair", patch
                    else:
                        decision = "USER_DECISION" if answer else "AGENT_UNAVAILABLE"
                except (NotStarted, ValueError, Conflict, TimeoutError):
                    decision = "AGENT_UNAVAILABLE"
        with rt.store.tx() as c:
            current = rt.store.load(c, run)
            state = current.state
            if state.state_version != s.state_version:
                return False
            state.budget.elapsed_ms += int((monotonic() - start) * 1000)
            if rt.limits.exhausted(state.budget):
                decision, payload = "BUDGET", None
            rt.store.emit(
                c,
                state,
                "decision_recorded",
                "agent" if audit else "system",
                decision=decision,
                context=audit,
            )
            if payload:
                if decision == "repair":
                    state.budget.repairs_used += 1
                rt._queue(c, current, [decision], payload)
            else:
                rt._pause(
                    c,
                    current,
                    decision,
                    review=decision
                    in (
                        "USER_DECISION",
                        "REPAIR_LIMIT",
                        "COMPONENT_AVAILABLE",
                        "COMPOSITION_AVAILABLE",
                    ),
                )
            rt._save(c, current)
            return bool(payload)
