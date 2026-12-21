import json

from test_v4_a import done, make, ready
from test_v41_experiments import fixture_video
from test_v41_memory import rule, seed

from perihelion.runtime import memory, studio_engine
from perihelion.runtime.store import Store
from perihelion.runtime.workflow_v4 import Workflow

pytest_plugins = ["test_v41_experiments"]


def test_live_cross_project_feedback(studio):
    root, w, client, path = studio
    owner = root.parent
    other = owner / ("c" * 32)
    w2 = Workflow(Store(other), other.name, other.name, other.name)
    (other / "brief.json").write_text("{}")
    cmd = {
        "op": "confirm",
        "evidence_ids": [seed(owner)],
        "scope": "global",
        "target": "focus",
        "desired": "局部放大",
    }
    url = path + "/memory"
    active = client.post(url, json=cmd).json()
    entries = memory.catalog(owner, None)
    history = memory.history(owner)
    for job, worker in [(root, w), (other, w2)]:
        fixture_video(job, worker)
        ctx = memory.resolve_context(entries, job.name, scenes=["demo"], signal="explicit")
        memory.record(worker, "plan.x", {"seg": ctx})
        memory.record(worker, "1" * 32, {"s": ctx})
        memory.record(worker, "2" * 32, {"s": ctx})
        memory.record(worker, "failed", {"s": ctx})

    def report():
        return client.get(url).json()["rules"][0]["evaluations"]

    before = w.snapshot(), w2.snapshot()
    assert report()[0]["total"] == 4
    assert not (owner / "experiments").exists()

    def vote(job, value, i=0):
        base = f"/v4/jobs/{job.name}/bench"
        rows = client.get(base).json()["rows"]
        row = [x for x in rows if x["track"] == "memory"][i]
        payload = {
            "item": row["item"],
            "version": row["vote"].get("version", 0),
            "value": value,
            "note": "不能送入生成提示",
        }
        assert client.post(base + "/label", json=payload).status_code == 200

    vote(root, "follow")
    vote(root, "miss", 1)
    vote(other, "interfere")
    vote(other, "unknown", 1)
    (summary,) = report()
    assert summary["projects"] == summary["groups"] == 2
    assert summary["judged"] == 3 and summary["counts"]["unknown"] == 1
    assert summary["interference"]["rate"] == 1 and summary["follow"]["rate"] == 0.5
    assert summary["replay"] == {"available": 3, "blocked": 3, "applicable": 2, "interference": 1}
    assert "不能送入生成提示" not in str(summary)
    assert client.post(path + "/bench/freeze").status_code == 200
    vote(root, "undo")
    vote(other, "ignore")
    (updated,) = report()
    assert updated["judged"] == 2 and updated["counts"]["pending"] == 1
    assert updated["interference"]["rate"] == updated["follow"]["rate"] == 0
    assert memory.history(owner) == history and memory.catalog(owner, None) == entries
    assert (w.snapshot(), w2.snapshot()) == before
    change = dict(cmd, id=active["id"], version=1, routing="material_focus")
    assert client.post(url, json=change).status_code == 200
    current, old = report()
    assert current["version"] == 2 and current["total"] == 0
    assert current["follow"]["rate"] is None and old == updated
    client.cookies.clear()
    assert client.get(url).status_code == 404


def test_skipped_review_is_separate_and_version_bound(studio):
    root, w, client, path = studio
    cmd = {
        "op": "confirm",
        "scope": "global",
        "evidence_ids": [seed(root.parent)],
        "desired": "原地放大",
        "target": "focus",
        "routing": "material_focus",
    }
    url = path + "/memory"
    assert client.post(url, json=dict(cmd, target="layout")).status_code == 422
    assert client.post(url, json=cmd).status_code == 200
    entries = memory.catalog(root.parent, None)
    fixture_video(root, w)
    ctx = memory.resolve_context(entries, root.name, signal="irrelevant")
    memory.record(w, "1" * 32, {"s": ctx})
    memory.record(
        w, "2" * 32, {"s": memory.resolve_context(entries, root.name, current={"focus": ""})}
    )
    bench = path + "/bench"
    (row,) = [x for x in client.get(bench).json()["rows"] if x["track"] != "creative"]
    assert row["track"] == "memory_skip" and row["rule"]["reason"] == "irrelevant"
    payload = {"item": row["item"], "version": 0, "value": "false_skip"}
    assert client.post(bench + "/label", json=dict(payload, value="miss")).status_code == 422
    assert client.post(bench + "/label", json=payload).status_code == 200
    metrics = client.get(bench).json()["metrics"]
    rule_view = client.get(url).json()["rules"][0]
    assert not rule_view["usage"]
    (stats,) = rule_view["evaluations"]
    assert stats["false_skip"] == metrics["rates"]["false_skip"]
    assert stats["false_skip"]["rate"] == 1 and stats["follow"]["rate"] is None
    assert metrics["memory"]["total"] == 0


def test_guarded_focus_does_not_consume_budget_or_fall_back():
    scoped = dict(rule("a", "scene", "demo"), routing="material_focus")
    others = [rule(str(i), target=f"z{i}") for i in range(3)]
    entries = [scoped, rule("fallback"), *others]
    out = memory.resolve_context(entries, "p", scenes=["demo"], signal="explicit")
    assert [x["id"] for x in out["effective"]] == ["0", "1", "2"]
    assert memory.focus_signal("淡化背景，读清数字") == "evidence"
    assert memory.focus_signal("请不要放大") == "explicit"
    assert memory.focus_signal("", None) == "uncertain"
    assert memory.focus_signal("", False) == "irrelevant"
    assert memory.resolve_context([rule("legacy")], "p", signal="irrelevant")["effective"]


def test_producer_suppresses_rule_in_actual_model_payload(tmp_path, monkeypatch):
    root = tmp_path / "job"
    w = make(root)
    (task,) = ready(w)
    pref = dict(rule("a", text="只在合适时放大数字"), routing="material_focus")
    monkeypatch.setattr(
        memory, "catalog", lambda *_: [pref, rule("b", target="color", text="浅蓝")]
    )
    monkeypatch.setattr("perihelion.render.freeform.render_scene", lambda *a, **kw: done(task))
    calls = []

    def model(worker, folder, role, data, task):
        calls.append(json.dumps(data, ensure_ascii=False))
        return {"html": "ok"}

    studio_engine.render(w, root, task, None, model, direction="请勿放大")
    assert len(calls) == 1 and "浅蓝" in calls[0] and "只在合适时放大数字" not in calls[0]
    ctx = memory.contexts(w)[0]["items"]["0"]
    assert ctx["skipped"][0]["reason"] == "explicit"
