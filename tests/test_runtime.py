"""Offline M7 contract and failure-injection tests. No live model or real approval."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime import Limits, Ports, Runtime
from perihelion.runtime.agents import AgentRouter, CodexAdapter, MockAgentAdapter, NotStarted
from perihelion.runtime.api import create_router
from perihelion.runtime.context import ContextBuilder
from perihelion.runtime.graph import ExecutionPlan, Task
from perihelion.runtime.models import AgentState, RunCommand
from perihelion.runtime.ports import Simulation, count, frames, reply
from perihelion.runtime.store import Conflict, confined, uid

DOCS = Path(__file__).resolve().parents[1] / "docs"
SIZE = {"width": 160, "height": 90, "fps": 30}


def create(rt, mode="mock", key="create"):
    ref = rt.register_plan(DOCS, "m6_example.json", mode)
    return {
        "schema_version": "run_create.v1",
        "project_id": "demo",
        "group_id": "memory",
        "segment_ids": ["seg1"],
        "source_revision": 0,
        "intent_run_id": 0,
        "revision": 1,
        "command_id": key,
        "execution": mode,
        "plan_ref": ref.model_dump(),
    }


def command(s, op="preview", payload=None):
    return {
        "schema_version": "run_command.v1",
        "command_id": uid(),
        "expected_state_version": s.state_version,
        "expected_revision": s.revision,
        "op": op,
        "payload": SIZE if payload is None else payload,
    }


def submit(rt, s, op="preview", payload=None):
    return rt.command(s.run_id, command(s, op, payload))


@pytest.fixture
def demo(tmp_path):
    rt = Runtime(tmp_path)
    return rt, rt.create(create(rt))


def test_frames():
    p = json.loads((DOCS / "m6_example.json").read_bytes())
    a = next(a for a in p["actions"] if a["op"] == "focus")
    assert count(p, 30) == 240
    assert frames(p["start_ms"] + a["start_ms"], 30) - frames(p["start_ms"], 30) == 186


def test_graph():
    def graph(edges):
        return ExecutionPlan(
            plan_id="one",
            plan_version=1,
            revision=1,
            tasks=[Task(task_id=k, kind="task", depends_on=v) for k, v in edges.items()],
        )

    g = graph({"a": [], "b": [], "c": ["a", "b"]})
    assert len(g.ready()) == 2
    with pytest.raises(ValueError):
        g.change("c", "running")
    for key in ("b", "a"):
        g.change(key, "running", uid())
        g.change(key, "succeeded")
    assert g.ready()[0].task_id == "c"
    for bad in ({"a": ["a"]}, {"a": ["b"]}, {"a": ["b"], "b": ["a"]}):
        with pytest.raises(ValueError):
            graph(bad)


def test_replay_and_conflict(tmp_path):
    rt = Runtime(tmp_path)
    body = create(rt)
    s = rt.create(body)
    assert len(s.model_dump()) == 22
    assert s.state_version == 1
    cmd = command(s)
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(lambda _: rt.command(s.run_id, cmd), range(2))
    assert a == b
    rt.tick(s.run_id)
    assert rt.command(s.run_id, cmd) == a and rt.create(body) == s
    with pytest.raises(Conflict):
        rt.command(s.run_id, cmd | {"op": "preflight"})
    with pytest.raises(Conflict):
        submit(rt, s)
    with pytest.raises(Conflict):
        rt.create(body | {"segment_ids": ["changed"]})
    with rt.store.tx(False) as c:
        assert c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1


@pytest.mark.parametrize("delta", [{"fps": True}, {"fps": 0}, {"path": "secret"}, {"width": 1.5}])
def test_strict(demo, delta):
    _, s = demo
    with pytest.raises(ValueError):
        RunCommand.model_validate(command(s, payload=SIZE | delta))


def test_demo_recovery_feedback(demo, tmp_path):
    rt, s = demo
    submit(rt, s)
    wait = rt.drain(s.run_id)
    assert wait.wait_reason == "asset_confirmation"
    rt = Runtime(tmp_path)
    candidate = rt.store.get(s.run_id).candidates[0]
    with pytest.raises(ValueError):
        submit(rt, wait, "confirm_asset", candidate | {"sha256": "0" * 64})
    submit(rt, wait, "confirm_asset", candidate)
    done = rt.drain(s.run_id)
    assert done.status == "preview_ready" and done.revision == 2
    aid = done.latest_success.ref.artifact_id
    assert not done.selected and not done.approved
    for op, payload in [("export", SIZE), ("select_preview", {"artifact_id": aid})]:
        with pytest.raises(Conflict):
            submit(rt, done, op, payload)
    with pytest.raises(ValueError):
        AgentState.model_validate(
            done.model_dump() | {"selected": done.latest_success.model_dump()}
        )
    fb = {
        "schema_version": "human_feedback.v1",
        "feedback_id": "fb",
        "revision": 2,
        "artifact_id": aid,
        "action_ids": ["a2"],
        "decision": "accept",
        "scope": "group",
        "instruction": "私密原话",
        "reason": "好",
    }
    feedback = submit(rt, done, "feedback", fb)
    assert submit(rt, feedback, "feedback", fb) == feedback and not feedback.approved
    assert "私密原话" not in str(rt.store.events(s.run_id))
    submit(rt, feedback, "preflight")
    assert rt.drain(s.run_id).status == "preview_ready"
    with rt.store.tx(False) as c:
        assert (
            c.execute("SELECT count(*) FROM checkpoints").fetchone()[0]
            == rt.get(s.run_id).state_version
        )


def test_outbox(demo):
    rt, s = demo
    submit(rt, s)
    assert rt.store.flush(None) == 0

    class Sink:
        def append(self, event):
            return {"accepted": True, "event_id": event["event_id"]}

    assert rt.store.flush(Sink()) == 2
    assert not rt.store.flush(Sink())
    assert rt.store.events(s.run_id, after=42) == {"items": [], "next_after": 42}


def test_cancel_late(demo, tmp_path):
    rt, s = demo
    submit(rt, s)
    active, call, _ = rt._claim(s.run_id)
    cancelled = submit(rt, active, "cancel", {})
    assert rt._finish(call, reply(call), {}, None, 0) == cancelled
    assert Runtime(tmp_path).recover(s.run_id) == cancelled
    with pytest.raises(Conflict):
        submit(rt, cancelled, "resume", {})


def test_v3_late(demo):
    rt, s = demo

    class Edits:
        def apply(self, change):
            assert change.revision == change.input["expected"]
            plan = change.input["plan"] | {
                "revision": 3 if change.revision == 1 else 4,
                "status": "proposed",
            }
            return reply(change, output={"plan": plan})

    rt.ports["mock"] = Ports(planner=Edits())
    edit = {"action_ids": ["a2"], "instruction": "减半"}
    submit(rt, s, "edit", edit)
    s = rt.tick(s.run_id)
    assert s.revision == 3
    submit(rt, s)
    active, call, _ = rt._claim(s.run_id)
    submit(rt, active, "edit", edit)
    latest = rt.tick(s.run_id)
    assert latest.revision == 4
    assert rt._finish(call, reply(call), {}, None, 0) == latest


def test_expired_lease(demo, tmp_path):
    rt, s = demo
    submit(rt, s)
    rt._claim(s.run_id)
    with rt.store.tx() as c:
        c.execute("UPDATE attempts SET lease=0")
    rt = Runtime(tmp_path)
    stopped = rt.recover(s.run_id)
    assert stopped.wait_reason == "UNKNOWN_OUTCOME"
    assert rt.tick(s.run_id) == stopped and stopped.next_actions == ["cancel"]


def test_retry_identity(demo):
    rt, s = demo
    calls = []

    class Broken:
        def render(self, call):
            calls.append(call)
            return reply(call, "failed", code="OFFLINE", retryable=True)

    rt.ports["mock"] = Ports(renderer=Broken())
    submit(rt, s)
    result = rt.drain(s.run_id)
    assert result.wait_reason == "REPEATED_FAILURE"
    assert result.budget.transport_retries_used == 1
    a, b = calls
    assert a.step_id == b.step_id and a.idempotency_key == b.idempotency_key
    assert a.attempt_id != b.attempt_id and a.input["output_dir"] != b.input["output_dir"]


def test_budget(demo):
    rt, s = demo
    rt.limits = Limits(elapsed_ms=0)
    submit(rt, s)
    assert rt.drain(s.run_id).wait_reason == "BUDGET"


@pytest.mark.parametrize(
    ("route", "reason"),
    [
        ("review", "REVIEW_REQUIRED"),
        ("component", "COMPONENT_REQUIRED"),
        ("planner", "REVISION_REQUIRED"),
        ("unexpected", "UNKNOWN_ROUTE"),
        ("renderer", "TOOL_BLOCKED"),
    ],
)
def test_routes(demo, route, reason):
    rt, s = demo

    class Fault(Simulation):
        def render(self, call):
            r = super().render(call)
            if r.status == "blocked":
                r.output["diagnostics"][0].update(route=route, code="TEST")
            return r

    rt.ports["mock"] = Fault(rt.store).ports()
    submit(rt, s)
    assert rt.drain(s.run_id).wait_reason == reason


@pytest.mark.parametrize("bad", ["video", "exit", "attempt", "outside"])
def test_bad_render(demo, bad):
    rt, s = demo

    class Bad(Simulation):
        def render(self, call):
            r = super().render(call)
            if call.input["mode"] == "preview":
                if bad == "video":
                    (self.store.root / call.input["output_dir"] / "test.mp4").write_bytes(b"x")
                if bad == "exit":
                    r.output["actual_exit_state"] = {}
                if bad == "attempt":
                    r.output["attempt_id"] = "wrong"
                if bad == "outside":
                    r.output["artifacts"]["video"] = "../test.mp4"
            return r

    rt.ports["mock"] = Bad(rt.store, missing=False).ports()
    submit(rt, s)
    final = rt.drain(s.run_id)
    assert final.status == "blocked" and not final.latest_success


def test_live_unconfigured(tmp_path):
    rt = Runtime(tmp_path)
    s = rt.create(create(rt, "live"))
    with pytest.raises(Conflict):
        submit(rt, s, "export")
    submit(rt, s)
    assert rt.drain(s.run_id).status == "blocked"


def test_api(tmp_path):
    rt = Runtime(tmp_path)
    app = FastAPI()
    app.include_router(create_router(rt, lambda req, project: req.headers.get("test") == "yes"))
    client = TestClient(app)
    url = "/api/runtime/v1/runs"
    body = create(rt)
    assert client.post(url, json=body).status_code == 403
    client.headers["test"] = "yes"
    s = AgentState.model_validate(client.post(url, json=body).json())
    url += "/" + s.run_id
    assert client.get(url).json() == s.model_dump()
    assert client.get(url + "/events").json()["next_after"] == 1
    assert client.get(url + "/artifacts/" + s.plan_ref.artifact_id).status_code == 200
    assert client.post(url + "/commands", json=command(s)).status_code == 202
    assert client.post(url + "/commands", json=command(s)).status_code == 409
    assert client.post(url + "/commands", json=command(s) | {"bad": 1}).status_code == 422
    with pytest.raises(ValueError):
        confined(tmp_path, "../plan.json")


def test_context(demo):
    rt, s = demo

    class Missing:
        def retrieve(self, q):
            raise OSError

    rt.ports["mock"] = Ports(memory=Missing())
    builder = ContextBuilder(rt)
    ctx = builder.build(
        s.run_id,
        "repair",
        "回弹减半",
        ["suggest_edit"],
        target_ids=["a2"],
        resources={"capabilities": ["x" * 10000], "memory": ["invalid"]},
        diagnostic={"api_key": "secret"},
    )
    assert ctx.omitted == ["capabilities"] and ctx.degraded == ["memory_unavailable"]
    assert "secret" not in ctx.model_dump_json()
    assert ctx.required["actions"][0]["action_id"] == "a2"
    with pytest.raises(ValueError):
        builder.build(s.run_id, "planning", "test", ["ask_user"], budget=5)


async def test_mock_agent(demo):
    rt, s = demo
    ctx = ContextBuilder(rt).build(s.run_id, "planning", "test", ["ask_user"])
    router = AgentRouter(
        rt.store, mock=MockAgentAdapter(rt.store, {"action": "ask_user", "reason": "which"})
    )
    job = await router.submit(ctx, "abc")
    await asyncio.gather(*router.mock.active.values())
    assert (await router.get_result(job)).action == "ask_user"
    submit(rt, s)
    assert await router.get_status(job) == "stale"
    assert await router.get_result(job) is None


@pytest.mark.parametrize("unknown", [False, True])
async def test_pull_fallback(tmp_path, unknown):
    rt = Runtime(tmp_path)
    s = rt.create(create(rt, "live"))
    ctx = ContextBuilder(rt).build(s.run_id, "planning", "choose", ["ask_user"])

    async def unavailable(ctx):
        if unknown:
            raise TimeoutError
        raise NotStarted

    adapter = CodexAdapter(rt.store, invoke=unavailable)
    router = AgentRouter(rt.store, codex=adapter, allow_pull=True)
    job = await router.submit(ctx, "one")
    await asyncio.gather(*adapter.active.values())
    if unknown:
        assert await router.get_status(job) == "unknown"
        assert not router.grok.pending("demo")
        return
    assert await router.get_status(job) == "queued"
    assert router.grok.pending("demo") == [job]
    lease, request = router.grok.claim(job)
    assert not router.grok.claim(job)
    assert request == ctx
    with pytest.raises(ValueError):
        router.grok.report(job, lease, {"action": "search_asset", "reason": "not allowed"})
    assert router.grok.report(job, lease, {"action": "ask_user", "reason": "confirm"})
    assert (await router.get_result(job)).action == "ask_user"
    assert not router.grok.report(job, lease, {})


def test_mock_edit_restore(demo):
    rt, s = demo
    submit(rt, s, "edit", {"action_ids": ["a2"], "instruction": "回弹减半"})
    s = rt.drain(s.run_id)
    assert s.revision == 2
    with rt.store.tx(False) as c:
        assert rt._plan(c, s)["actions"][1]["params"]["amplitude_ratio"] == 0.03
    submit(rt, s, "restore", {"revision": 1})
    s = rt.drain(s.run_id)
    with rt.store.tx(False) as c:
        assert s.revision == 3 and rt._plan(c, s)["actions"][1]["params"]["amplitude_ratio"] == 0.06


def test_verified_recovery(demo):
    rt, s = demo
    submit(rt, s)
    _, call, _ = rt._claim(s.run_id)
    with rt.store.tx() as c:
        c.execute("UPDATE attempts SET lease=0")
    s = rt.recover(s.run_id)
    assert rt.reconcile_unsubmitted(s.run_id, lambda _: "not_sure") == s
    s = rt.reconcile_unsubmitted(s.run_id, lambda _: "not_submitted")
    submit(rt, s, "resume", {})
    _, second, _ = rt._claim(s.run_id)
    assert second.idempotency_key == call.idempotency_key and second.attempt_id != call.attempt_id


@pytest.mark.parametrize("drift", [True, False])
def test_isolated_approval_contract(tmp_path, drift):
    # Fixtures only, no actual approval or export.
    rt = Runtime(tmp_path)
    deps = {"base": "a" * 64, "style": None, "components": {}, "assets": [], "captions": None}

    class Provider:
        def render(self, job):
            return Simulation(rt.store, missing=False).render(job)

        def apply(self, change):
            assert change.input["op"] == "approve"
            return reply(change, output={"plan": change.input["plan"] | {"status": "approved"}})

    provider = Provider()
    rt.ports["live"] = Ports(
        renderer=provider,
        planner=provider,
        dependencies=lambda *_: deps.copy(),
        approval_verified=lambda *_: True,
    )
    s = rt.create(create(rt, "live"))
    submit(rt, s)
    s = rt.drain(s.run_id)
    first = s.latest_success.ref.artifact_id
    submit(rt, s)
    s = rt.drain(s.run_id)
    assert s.latest_success.ref.artifact_id != first
    s = submit(rt, s, "select_preview", {"artifact_id": first})
    assert s.selected.ref.artifact_id == first and not s.approved
    submit(rt, s, "approve", {"artifact_id": first, "plan_sha256": s.plan_ref.sha256})
    s = rt.drain(s.run_id)
    assert s.status == "accepted"
    if drift:
        deps["base"] = "b" * 64
    submit(rt, s, "export", SIZE)
    s = rt.drain(s.run_id)
    if drift:
        assert s.status == "awaiting_review" and not s.exported and not s.approved
    else:
        assert s.status == "exported" and not s.next_actions
        assert rt.store.events(s.run_id)["items"][-1]["payload"]["scope"] == "group"


def test_lazy_context_and_memory(demo):
    rt, s = demo

    class Memory:
        def retrieve(self, query):
            assert query["group_id"] == "memory"
            return {
                "items": [
                    {
                        "schema_version": "memory_record.v1",
                        "memory_id": str(i),
                        "project_id": project,
                        "scope": "project",
                        "condition": "列表",
                        "suggestion": "保留",
                        "exceptions": [],
                        "evidence_event_ids": ["evt1"],
                        "version": 1,
                        "status": status,
                    }
                    for i, (project, status) in enumerate(
                        [("demo", "confirmed"), ("demo", "revoked"), ("other", "confirmed")]
                    )
                ]
            }

    rt.ports["mock"] = Ports(memory=Memory())
    hits = []

    def load(s, key, item):
        hits.append(item)
        return "full"

    c = ContextBuilder(rt).build(
        s.run_id,
        "planning",
        "goal",
        ["suggest_edit"],
        valid_memory=lambda m, s: True,
        resources={"capabilities": [{"id": "a"}, {"id": "b"}]},
        load_details=load,
        detail_ids=["a"],
        constraints=["4.8 秒聚焦第四张"],
    )
    assert hits == ["a"] and c.audit()["memory_ids"] == ["0"]
    assert c.constraints == ["4.8 秒聚焦第四张"]
    with pytest.raises(ValueError):
        ContextBuilder(rt).build(
            s.run_id, "planning", "goal", ["ask_user"], load_details=load, detail_ids=["x"]
        )
    assert hits == ["a"]


async def test_grokbot_lease_expiry(tmp_path):
    rt = Runtime(tmp_path)
    s = rt.create(create(rt, "live"))
    ctx = ContextBuilder(rt).build(s.run_id, "repair", "goal", ["ask_user"])
    agent = AgentRouter(rt.store).grok
    job = await agent.submit(ctx, "key")
    lease, _ = agent.claim(job)
    with rt.store.tx() as c:
        c.execute("UPDATE agent_jobs SET expires=0 WHERE id=?", (job,))
    assert await agent.get_status(job) == "unknown"
    assert not agent.claim(job)
    assert not agent.report(job, lease, {"action": "ask_user", "reason": "late"})


def test_cross_run_artifact(demo):
    rt, s = demo
    s2 = rt.create(create(rt, key="second"))
    with rt.store.tx(False) as c, pytest.raises(LookupError):
        rt.store.read(c, s2, s.plan_ref.artifact_id)


async def test_local_session(demo):
    rt, s = demo
    builder = ContextBuilder(rt)
    ctx = builder.build(s.run_id, "development", "实现聚焦", ["ask_user"])
    mock = MockAgentAdapter(rt.store, {"action": "ask_user", "reason": "确认布局"})
    job = await mock.submit(ctx, "first")
    await asyncio.gather(*mock.active.values())
    followup = builder.build(s.run_id, "development", "修改间距", ["ask_user"], previous_jobs=[job])
    assert followup.evidence["session"][0]["advice"]["reason"] == "确认布局"
    with pytest.raises(ValueError):
        builder.build(s.run_id, "planning", "new", ["ask_user"], previous_jobs=[job])
    submit(rt, s)
    with pytest.raises(ValueError):
        builder.build(s.run_id, "development", "new", ["ask_user"], previous_jobs=[job])


async def test_codex_cli_boundary(tmp_path, monkeypatch):
    import sys

    rt = Runtime(tmp_path)
    s = rt.create(create(rt, "live"))
    ctx = ContextBuilder(rt).build(s.run_id, "planning", "demo", ["ask_user"])

    async def stub(*args, **opts):
        assert "OPENAI_API_KEY" not in opts["env"]
        assert "read-only" in args and "--output-schema" in args
        schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_bytes())
        assert schema["properties"]["action"]["enum"] == ["ask_user"]

        class FakeProcess:
            returncode = 0

            async def communicate(self, prompt):
                assert b"allowed_actions" in prompt
                return b'{"action":"ask_user","reason":"review"}', None

        return FakeProcess()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", stub)
    adapter = CodexAdapter(rt.store, backend="cli", binary=sys.executable)
    job = await adapter.submit(ctx, "cli")
    await asyncio.gather(*adapter.active.values())
    assert await adapter.get_status(job) == "ok"


async def test_cancel_advisory(demo):
    rt, s = demo
    ctx = ContextBuilder(rt).build(s.run_id, "planning", "goal", ["ask_user"])
    mock = MockAgentAdapter(rt.store, {"action": "ask_user", "reason": "check"})
    job = await mock.submit(ctx, "cancel")
    await mock.cancel(job)
    assert await mock.get_status(job) == "cancelled" and not await mock.get_result(job)
