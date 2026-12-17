"""Reproducible, offline planner experiment. No real provider, approval or export."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .agents import AgentRouter, MockAgentAdapter
from .policy import HybridPolicy
from .ports import Simulation
from .scheduler import Scheduler
from .service import Runtime
from .store import uid


class OverflowFixture(Simulation):
    route = "planner"

    def render(self, job):
        self.missing = job.revision == 2
        result = super().render(job)
        if result.status == "blocked":
            result.output["diagnostics"][0].update(
                route=self.route,
                code="LAYOUT_OVERFLOW",
                action_id="a2",
                asset_id=None,
                hint="Inspect bounce amplitude",
                expected="safe_rect",
            )
            result.error.code = "LAYOUT_OVERFLOW"
        return result


def trace(rt, run):
    """Read only event summaries and the current checkpoint, never feedback or media."""
    with rt.store.tx(False) as c:
        s = rt.store.load(c, run).state
        events = [
            json.loads(r[0])
            for r in c.execute("SELECT body FROM events WHERE run=? ORDER BY seq", (run,))
        ]
        attempts = c.execute("SELECT COUNT(*) FROM attempts WHERE run=?", (run,)).fetchone()[0]
        undelivered = c.execute(
            "SELECT COUNT(*) FROM events WHERE run=? AND delivered=0", (run,)
        ).fetchone()[0]
    return {
        "execution": s.execution,
        "status": s.status,
        "revision": s.revision,
        "wait_reason": s.wait_reason,
        "budget": s.budget.model_dump(),
        "attempts": attempts,
        "outbox_pending": undelivered,
        "events": [
            [
                e["seq"],
                e["revision"],
                e["type"],
                e["payload"].get("decision")
                or e["payload"].get("tool")
                or e["payload"].get("reason"),
            ]
            for e in events
        ],
    }


async def experiment(root, choice):
    rt = Runtime(root)
    rt.ports["mock"] = OverflowFixture(rt.store).ports()
    ref = rt.register_plan(Path(__file__).resolve().parents[3] / "docs", "m6_example.json")
    s = rt.create(
        {
            "schema_version": "run_create.v1",
            "command_id": uid(),
            "project_id": "demo",
            "group_id": "memory",
            "segment_ids": ["seg-1"],
            "revision": 1,
            "source_revision": 0,
            "intent_run_id": 0,
            "plan_ref": ref.model_dump(),
            "execution": "mock",
        }
    )
    scheduler = Scheduler(rt)
    mock = MockAgentAdapter(rt.store, {"action": choice, "reason": "simulated choice"})
    policy = HybridPolicy(AgentRouter(rt.store, mock=mock))
    for op, data in (
        ("edit", {"instruction": "回弹减半", "action_ids": ["a2"]}),
        ("preview", {"width": 320, "height": 180, "fps": 30}),
    ):
        rt.command(
            s.run_id,
            {
                "schema_version": "run_command.v1",
                "command_id": uid(),
                "expected_state_version": s.state_version,
                "expected_revision": s.revision,
                "op": op,
                "payload": data,
            },
        )
        s = (await scheduler.pump("demo", policy=policy))[s.run_id]
    return trace(rt, s.run_id)


if __name__ == "__main__":
    for action in ("ask_user", "suggest_edit"):
        with TemporaryDirectory() as root:
            print(json.dumps(asyncio.run(experiment(root, action)), ensure_ascii=False))
