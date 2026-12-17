"""Offline demo, no external credentials or persistent project changes."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .agents import AgentRouter, MockAgentAdapter
from .context import ContextBuilder
from .ports import count, frames
from .service import Runtime
from .store import uid


async def demonstrate_agent(rt, run):
    ctx = ContextBuilder(rt).build(run, "review", "Check the simulated preview", ["ask_user"])
    mock = MockAgentAdapter(
        rt.store, {"action": "ask_user", "reason": "Synthetic test pattern only"}
    )
    router = AgentRouter(rt.store, mock=mock)
    job = await router.submit(ctx, uid())
    while await router.get_status(job) == "running":
        await asyncio.sleep(0.01)
    advice = await router.get_result(job)
    if not advice:
        raise RuntimeError("mock advisory failed")
    print("MOCK advice", advice.action, "(not executed)")


def main():
    docs = Path(__file__).resolve().parents[3] / "docs"
    plan = json.loads((docs / "m6_example.json").read_bytes())
    a3 = next(a for a in plan["actions"] if a["action_id"] == "a3")
    print(
        "MOCK / synthetic test pattern only",
        count(plan, 30),
        "frames, focus at",
        frames(plan["start_ms"] + a3["start_ms"], 30) - frames(plan["start_ms"], 30),
    )
    with TemporaryDirectory() as root:
        rt = Runtime(root)
        ref = rt.register_plan(docs, "m6_example.json")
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

        def submit(op, payload):
            rt.command(
                s.run_id,
                {
                    "schema_version": "run_command.v1",
                    "command_id": uid(),
                    "expected_state_version": s.state_version,
                    "expected_revision": s.revision,
                    "op": op,
                    "payload": payload,
                },
            )
            return rt.drain(s.run_id)

        s = submit("preview", {"width": 320, "height": 180, "fps": 30})
        print(s.status, s.wait_reason)
        if s.wait_reason != "asset_confirmation":
            raise RuntimeError("expected fixture candidate")
        rt = Runtime(root)
        # Synthetic user command for the sole demo candidate, never used by the service.
        s = submit("confirm_asset", rt.store.get(s.run_id).candidates[0])
        print(s.status, "revision", s.revision, "next actions", s.next_actions)
        if s.status != "preview_ready":
            raise RuntimeError(str(s))
        asyncio.run(demonstrate_agent(rt, s.run_id))


if __name__ == "__main__":
    main()
