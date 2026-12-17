import asyncio
from dataclasses import replace

import pytest
from test_runtime import create, submit

from perihelion.runtime import Limits, Runtime
from perihelion.runtime.agents import AgentRouter, MockAgentAdapter
from perihelion.runtime.bridge import register_runtime_tools
from perihelion.runtime.context import ContextBuilder
from perihelion.runtime.lab import OverflowFixture as Overflow
from perihelion.runtime.planning import compile_local, verify_patch
from perihelion.runtime.policy import ComponentResolver, HybridPolicy
from perihelion.runtime.ports import Simulation, reply
from perihelion.runtime.scheduler import Scheduler


def scenario(tmp_path, limits=None):
    rt = Runtime(tmp_path, limits=limits or Limits())
    sim = Overflow(rt.store)
    rt.ports["mock"] = sim.ports()
    s = rt.create(create(rt))
    submit(rt, s, "edit", {"instruction": "回弹减半", "action_ids": ["a2"]})
    submit(rt, rt.drain(s.run_id))
    return rt, s.run_id, sim


@pytest.mark.parametrize(
    "action,limit,expected",
    [
        ("suggest_edit", 2, None),
        ("ask_user", 2, "USER_DECISION"),
        ("suggest_edit", 0, "REPAIR_LIMIT"),
    ],
)
def test_hybrid(tmp_path, action, limit, expected):
    rt, run, _ = scenario(tmp_path, Limits(repairs=limit))
    mock = MockAgentAdapter(rt.store, {"action": action, "reason": "test"})
    policy = HybridPolicy(AgentRouter(rt.store, mock=mock))
    s = asyncio.run(Scheduler(rt).run([run, run], policy=policy))[run]
    assert s.wait_reason == expected
    assert s.budget.repairs_used == int(expected is None)
    assert s.revision == (2 if expected else 3)
    if not expected:
        assert s.status == "preview_ready"
        with rt.store.tx(False) as c:
            assert rt._plan(c, s)["actions"][1]["params"]["amplitude_ratio"] == 0.015


def test_patch_scope():
    with pytest.raises(ValueError):
        verify_patch(
            {"actions": [], "locks": ["base"]},
            {"revision": 3, "actions": [], "locks": []},
            {"action_ids": []},
        )


@pytest.mark.parametrize(
    "match,compose,expected",
    [
        (True, False, "COMPONENT_AVAILABLE"),
        (False, True, "COMPOSITION_AVAILABLE"),
        (False, False, "COMPONENT_ACCEPTANCE_REQUIRED"),
    ],
)
def test_component(tmp_path, match, compose, expected):
    rt, run, sim = scenario(tmp_path)
    sim.route = "component"
    calls = []

    class Intake:
        def request(self, call):
            calls.append(call)
            return reply(call, output={"request_id": call.input["request_id"]})

    rt.ports["mock"] = replace(sim.ports(), component=Intake())
    resolver = ComponentResolver(
        lambda *_: match,
        lambda *_: compose,
        lambda *_: {
            "schema_version": "component_request.v1",
            "request_id": "req",
            "project_id": "demo",
            "group_id": "memory",
            "revision": 2,
            "references": [],
            "instruction": "comparison",
            "slots": {},
            "editable": [],
            "missing_assets": [],
        },
    )
    policy = HybridPolicy(components=resolver)
    for _ in range(2):
        s = asyncio.run(Scheduler(rt).run([run], policy=policy))[run]
        assert s.wait_reason == expected
    assert len(calls) == int(not match and not compose)
    assert not s.approved


def test_inspect(tmp_path):
    sched = Scheduler(Runtime(tmp_path))
    graph = compile_local(
        [
            {"task_id": str(i), "kind": k, "depends_on": d}
            for i, (k, d) in enumerate(
                [
                    ("inspect_assets", []),
                    ("inspect_layout", []),
                    ("inspect_assets", []),
                    ("inspect_timing", ["0", "1"]),
                ]
            )
        ],
        1,
    )
    calls = []

    async def check():
        calls.append(1)
        await asyncio.sleep(0.01)
        return len(calls)

    g, values = asyncio.run(
        sched.inspect(graph, {"inspect_assets": check, "inspect_layout": check}, "scope")
    )
    assert values == {"0": 2, "1": 2, "2": 2}
    assert g.tasks[-1].status == "failed"
    with pytest.raises(ValueError):
        compile_local([{"task_id": "1", "kind": "export", "depends_on": []}], 1)


def test_bridge(tmp_path):
    rt = Runtime(tmp_path)
    s = rt.create(create(rt, "live"))
    ctx = ContextBuilder(rt).build(s.run_id, "repair", "fix", ["ask_user"])
    grok = AgentRouter(rt.store).grok
    job = asyncio.run(grok.submit(ctx, "one"))
    tools = {}

    class Host:
        def tool(self):
            def register(fn):
                tools[fn.__name__] = fn
                return fn

            return register

    scope = "other"
    register_runtime_tools(Host(), grok, lambda: scope)
    assert not tools["runtime_pending"]()
    with pytest.raises(PermissionError):
        tools["runtime_claim"](job)
    scope = "demo"
    assert tools["runtime_pending"]() == [job]
    lease = tools["runtime_claim"](job)["lease"]
    with pytest.raises(ValueError):
        tools["runtime_report"](job, lease, {"action": "suggest_edit", "reason": "x"})
    answer = {"action": "ask_user", "reason": "x"}
    assert tools["runtime_report"](job, lease, answer)
    assert not tools["runtime_report"](job, lease, answer)


def test_asset_inbox(tmp_path):
    from perihelion.runtime import Ports
    from perihelion.runtime.assets import AssetInbox

    rt = Runtime(tmp_path)

    class Provider:
        def render(self, job):
            return Simulation(rt.store).render(job)

    inbox = AssetInbox(
        rt, lambda project, i: project == "demo" and i.asset_id == "approved-catalog-id"
    )
    rt.ports["live"] = Ports(
        asset=inbox,
        renderer=Provider(),
        dependencies=lambda *_: dict.fromkeys(
            ["base", "style", "components", "assets", "captions"]
        ),
    )
    s = rt.create(create(rt, "live"))
    submit(rt, s)
    s = rt.drain(s.run_id)
    assert s.wait_reason == "ASSET_PENDING" and "resume" not in s.next_actions
    assert inbox.claim("other") == {}
    job = inbox.claim("demo")
    assert job["query"]["asset_ids"] == ["background"]
    items = [
        {"asset_id": "approved-catalog-id", "sha256": "a" * 64, "candidate_set_id": job["job_id"]}
    ]
    assert not inbox.report("other", job["job_id"], job["lease"], items)
    assert inbox.report("demo", job["job_id"], job["lease"], items)
    assert not inbox.report("demo", job["job_id"], job["lease"], items)
    s = rt.drain(s.run_id)
    assert s.wait_reason == "asset_confirmation" and rt.store.get(s.run_id).candidates == items
    assert s.revision == 1 and not s.selected


def test_deadline(tmp_path):
    from threading import Event

    from perihelion.runtime import Ports

    rt = Runtime(tmp_path, limits=Limits(timeout_ms=80))
    release = Event()
    finished = Event()

    class Slow:
        def render(self, call):
            release.wait(3)
            finished.set()
            return reply(call, "failed", code="LATE")

    rt.ports["mock"] = Ports(renderer=Slow())
    s = rt.create(create(rt))
    submit(rt, s)
    try:
        state = rt.tick(s.run_id)
        assert state.wait_reason == "UNKNOWN_OUTCOME" and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(2) and rt.tick(s.run_id) == state


def test_budget_zero(tmp_path):
    rt = Runtime(tmp_path, limits=Limits(tokens=0))
    s = rt.create(create(rt))
    submit(rt, s)
    assert rt.tick(s.run_id).wait_reason == "BUDGET"
    with pytest.raises(ValueError):
        Limits(timeout_ms=-1)


def test_reconcile_preview(tmp_path):
    from perihelion.runtime.store import Conflict

    rt = Runtime(tmp_path)
    rt.ports["mock"] = Simulation(rt.store, missing=False).ports()
    s = rt.create(create(rt))
    submit(rt, s)
    rt.tick(s.run_id)
    _, call, _ = rt._claim(s.run_id)
    observed = rt.ports["mock"].renderer.render(call)
    with rt.store.tx() as c:
        c.execute("UPDATE attempts SET lease=0")
    rt = Runtime(tmp_path)
    assert rt.recover(s.run_id).wait_reason == "UNKNOWN_OUTCOME"
    bad = observed.model_copy(update={"attempt_id": "other"})
    with pytest.raises(Conflict):
        rt.reconcile_completed(s.run_id, lambda _: bad)
    assert rt.reconcile_completed(s.run_id, lambda _: observed).status == "preview_ready"
    with pytest.raises(Conflict):
        rt.reconcile_completed(s.run_id, lambda _: observed)
    with rt.store.tx(False) as c:
        assert c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 2


def test_reconcile_edit(tmp_path):
    rt = Runtime(tmp_path)
    s = rt.create(create(rt))
    submit(rt, s, "edit", {"instruction": "回弹减半", "action_ids": ["a2"]})
    _, call, _ = rt._claim(s.run_id)
    observed = rt.ports["mock"].planner.apply(call)
    rt._finish(call, reply(call, "unknown", code="LOST"), {}, None, 15)
    assert rt.reconcile_completed(s.run_id, lambda _: observed).revision == 2


def test_pump_restart(tmp_path):
    rt = Runtime(tmp_path)
    runs = [rt.create(create(rt, key=str(i))) for i in range(3)]
    for s in runs:
        submit(rt, s)
    sched = Scheduler(Runtime(tmp_path))
    assert asyncio.run(sched.pump("other")) == {}
    batch = asyncio.run(sched.pump("demo", foreground=runs[1].run_id))
    assert len(batch) == 3 and all(s.wait_reason == "asset_confirmation" for s in batch.values())
    assert asyncio.run(Scheduler(rt).pump("demo")) == {}


def test_function_call(tmp_path):
    import json

    from perihelion.runtime.functions import function_invoker, parse

    rt = Runtime(tmp_path)
    s = rt.create(create(rt))
    ctx = ContextBuilder(rt).build(s.run_id, "repair", "inspect", ["ask_user"])
    call = {
        "type": "function_call",
        "name": "choose_action",
        "arguments": json.dumps({"action": "ask_user", "reason": "needs review"}),
    }

    async def complete(context, tools):
        assert tools[0]["parameters"]["properties"]["action"]["enum"] == ["ask_user"]
        return call

    assert asyncio.run(function_invoker(complete)(ctx)).action == "ask_user"
    with pytest.raises(ValueError):
        parse(ctx, call | {"name": "export"})
    with pytest.raises(ValueError):
        parse(ctx, call | {"arguments": json.dumps({"action": "suggest_edit", "reason": "x"})})


def test_pull_resume(tmp_path):
    from perihelion.runtime import Ports

    rt = Runtime(tmp_path)
    sim = Overflow(rt.store)

    class Fixture:
        def render(self, job):
            return sim.render(job)

        def apply(self, change):
            return sim.apply(change)

    api = Fixture()
    rt.ports["live"] = Ports(
        renderer=api,
        planner=api,
        dependencies=lambda *_: dict.fromkeys(
            ["style", "assets", "components", "captions", "base"]
        ),
    )
    s = rt.create(create(rt, "live"))
    submit(rt, s, "edit", {"instruction": "回弹减半", "action_ids": ["a2"]})
    submit(rt, rt.drain(s.run_id))
    router = AgentRouter(rt.store, allow_pull=True)
    policy = HybridPolicy(router)

    def pump():
        return asyncio.run(Scheduler(rt).pump("demo", policy=policy))[s.run_id]

    assert pump().wait_reason == "REVISION_REQUIRED"
    (job,) = router.grok.pending("demo")
    lease, _ = router.grok.claim(job)
    assert pump().wait_reason == "REVISION_REQUIRED"
    assert router.grok.report(job, lease, {"action": "suggest_edit", "reason": "ok"})
    assert pump().status == "preview_ready"


def test_approval_binding(tmp_path, monkeypatch):
    import json

    from perihelion.motion import __main__ as motion
    from perihelion.runtime.legacy import M5Approval
    from perihelion.runtime.models import ToolCall

    rt = Runtime(tmp_path)
    folder = tmp_path / "review"
    folder.mkdir()
    plan = {"status": "proposed"}
    (folder / "context.json").write_text("{}")
    (folder / "2.json").write_text(json.dumps({"plan": plan}))
    calls = []

    def approve(directory, choice, dest):
        calls.append((directory, choice))
        dest.write_text('{"status":"approved"}')

    monkeypatch.setattr(motion, "approve", approve)
    adapter = M5Approval(rt.store, lambda *_: (folder, 2))
    call = ToolCall(
        schema_version="tool_call.v1",
        run_id="run",
        step_id="step",
        attempt_id="attempt",
        idempotency_key="once",
        tool="Planner.apply",
        revision=1,
        timeout_ms=1000,
        input={
            "op": "approve",
            "plan": plan,
            "payload": {"artifact_id": "id", "plan_sha256": "a" * 64},
        },
    )
    for _ in range(2):
        assert adapter.apply(call).output["plan"]["status"] == "approved"
    assert calls == [(folder, 2)]


@pytest.mark.parametrize("bad", ["empty_snapshot", "manifest_frames", "manifest_hash", "keyframe"])
def test_artifact_gate(tmp_path, bad):
    import json

    from perihelion.runtime.store import digest

    rt = Runtime(tmp_path)

    class Tampered(Simulation):
        def render(self, call):
            result = super().render(call)
            if call.input["mode"] == "preview":
                folder = self.store.root / call.input["output_dir"]
                if bad == "empty_snapshot":
                    (folder / "snapshot.json").write_bytes(b"")
                    result.output["snapshot_sha256"] = digest(b"")
                elif bad == "keyframe":
                    (folder / "key.png").write_bytes(b"not a frame")
                else:
                    path = folder / "manifest.json"
                    manifest = json.loads(path.read_bytes())
                    manifest["frames" if bad == "manifest_frames" else "sha256"] = 0
                    path.write_text(json.dumps(manifest))
            return result

    rt.ports["mock"] = Tampered(rt.store, missing=False).ports()
    s = rt.create(create(rt))
    submit(rt, s)
    s = rt.drain(s.run_id)
    assert s.status == "blocked" and not s.latest_success
