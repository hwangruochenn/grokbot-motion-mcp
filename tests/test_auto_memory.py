import hashlib
import time

import pytest
import test_v4_a
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_v41_reviews import produce

from perihelion.runtime import auto_memory as auto
from perihelion.runtime import memory, studio_engine
from perihelion.runtime.scheduler import Workflow
from perihelion.runtime.store import Store, uid
from perihelion.runtime.studio_host import COOKIE, install


@pytest.fixture
def studio_auto(tmp_path, monkeypatch):
    key, token = "a" * 32, "b" * 64
    owner = tmp_path / hashlib.sha256(token.encode()).hexdigest()
    root = owner / key
    root.mkdir(parents=True)
    (root / "brief.json").write_text("{}")
    w = Workflow(Store(root), key, key, key, verify=lambda _: True)
    original = test_v4_a.cmd
    monkeypatch.setattr(
        test_v4_a,
        "cmd",
        lambda workflow, op, **kwargs: dict(
            original(workflow, op, **kwargs), project_id=key, workflow_id=key
        ),
    )
    app = FastAPI()
    install(app, tmp_path)
    client = TestClient(app, headers={"X-Studio": "creator"})
    client.cookies.set(COOKIE, token)
    return w, owner, client, f"/v4/jobs/{key}/"


def wait(w):
    for _ in range(300):
        if w.store.root not in auto.running:
            return
        time.sleep(0.01)
    pytest.fail("worker stuck")


def test_learn_edit_pair(studio_auto, monkeypatch):
    w, owner, client, url = studio_auto
    calls = []

    def ask(worker, directory, role, data):
        assert role == "auto_memory"
        calls.append(data)
        if data["verdict"] == "revise":
            return {"items": []}
        return {
            "items": [
                {
                    "op": "ADD",
                    "kind": "feedback",
                    "quote": "这样放大很好",
                    "reason": "认可修改",
                    "desired": "放大数字",
                    "topics": ["image"],
                    "scope": "global",
                    "target": "focus",
                }
            ]
        }

    monkeypatch.setattr(studio_engine, "ask", ask)
    first = produce(w)
    payload = dict(first, verdict="revise", note="数字太小了")
    for _ in range(2):
        assert client.post(url + "reviews?learn=true", json=payload).status_code == 200
    wait(w)
    assert len(calls) == 1
    test_v4_a.send(w, "edit", group_id="0", instruction="放大数字")
    (task,) = w.dispatch()
    w.finish(test_v4_a.done(task))
    new = dict(
        first, review_id=uid(), attempt_id=task.attempt_id, verdict="like", note="这样放大很好"
    )
    assert client.post(url + "reviews?learn=true", json=new).status_code == 200
    wait(w)
    assert calls[-1]["prior_problem"] == "数字太小了"
    assert "放大数字" in calls[-1]["revision"]
    assert not memory.catalog(owner, None)
    entry = client.get(url + "memory").json()["auto"][0]
    proposal = entry["items"][0]
    action = {"op": "accept", "source": entry["source"], "key": proposal["key"]}
    assert client.post(url + "auto-memory", json=action).status_code == 200
    assert client.post(url + "auto-memory", json=action).status_code == 409
    (rule,) = memory.catalog(owner, None)
    assert rule["desired"] == "放大数字" and len(rule["evidence"]) == 2
    assert (
        auto.proposals(
            {
                "items": [
                    {
                        "op": "ADD",
                        "kind": "feedback",
                        "quote": "这样放大很好",
                        "reason": "重复",
                        "desired": "放大数字",
                        "topics": ["image"],
                        "scope": "global",
                        "target": "focus",
                    }
                ]
            },
            [entry["source"]],
            {rule["id"]: rule},
            {"feedback": "这样放大很好"},
        )["items"]
        == []
    )


def test_invalid_source_and_noop(studio_auto, monkeypatch):
    w, _owner, client, url = studio_auto
    payload = dict(produce(w), verdict="like", note="文字节奏很好")
    monkeypatch.setattr(
        studio_engine,
        "ask",
        lambda *a: {
            "items": [
                {
                    "kind": "feedback",
                    "quote": "文字节奏很好",
                    "op": "DEPRECATE",
                    "id": "fake",
                    "reason": "bad",
                }
            ]
        },
    )
    client.post(url + "reviews?learn=true", json=payload).raise_for_status()
    wait(w)
    record = client.get(url + "memory").json()["auto"][0]
    assert record["state"] == "failed"
    assert (
        client.post(url + "auto-memory", json={"source": "fake", "op": "retry"}).status_code == 409
    )
    monkeypatch.setattr(studio_engine, "ask", lambda *a: {"items": []})
    client.post(
        url + "auto-memory", json={"source": record["source"], "op": "retry"}
    ).raise_for_status()
    wait(w)
    assert client.get(url + "memory").json()["auto"][0]["state"] == "noop"


def test_edit_and_undo(studio_auto, monkeypatch):
    w, owner, client, url = studio_auto
    produce(w)
    payload = {"group_id": "0", "instruction": "以后标题别挡住数据", "scope": "once"}
    event = test_v4_a.send(w, "edit", **payload)
    seen = []

    def ask(worker, folder, role, data):
        seen.append(data)
        return {
            "items": [
                {
                    "kind": "preference",
                    "quote": "标题别挡住数据",
                    "op": "ADD",
                    "desired": "标题避开数字",
                    "reason": "明确要求",
                }
            ]
        }

    monkeypatch.setattr(studio_engine, "ask", ask)
    auto.learn_edit(w, payload, event["event_id"])
    wait(w)
    assert seen[0]["shots"]
    record = client.get(url + "memory").json()["auto"][0]
    test_v4_a.send(w, "undo")
    assert (
        client.post(
            url + "auto-memory",
            json={"op": "accept", "key": record["items"][0]["key"], "source": record["source"]},
        ).status_code
        == 409
    )
    assert not memory.rules(owner)


@pytest.mark.parametrize("op", ["UPDATE", "MERGE", "DEPRECATE"])
def test_existing_rule_requires_acceptance(studio_auto, monkeypatch, op):
    w, owner, client, url = studio_auto
    first = produce(w)
    client.post(
        url + "reviews", json=dict(first, verdict="like", note="字号大点")
    ).raise_for_status()
    source = next(iter(memory.evidence(owner)))
    original = memory.decide(
        owner,
        w.store.root.name,
        memory.Decision(op="confirm", evidence_ids=[source], desired="字号大点"),
    )
    monkeypatch.setattr(
        studio_engine,
        "ask",
        lambda *args: {
            "items": [
                {
                    "kind": "feedback",
                    "quote": "字号大点",
                    "op": op,
                    "id": original["id"],
                    "desired": "标题加粗",
                    "reason": "调整",
                }
            ]
        },
    )
    client.post(url + "auto-memory", json={"op": "retry", "source": source}).raise_for_status()
    wait(w)
    record = client.get(url + "memory").json()["auto"][0]
    assert memory.rules(owner)[0]["version"] == 1
    client.post(
        url + "auto-memory",
        json={"op": "accept", "key": record["items"][0]["key"], "source": source},
    ).raise_for_status()
    new = memory.rules(owner)[0]
    assert new["version"] == 2
    assert new["status"] == ("paused" if op == "DEPRECATE" else "active")


def test_direct_preview(studio_auto, monkeypatch):
    w, owner, client, url = studio_auto
    produce(w)
    calls = []

    def ask(worker, folder, role, data):
        calls.append(data)
        return {
            "items": [
                {
                    "kind": "preference",
                    "quote": "标题用黑体",
                    "op": "ADD",
                    "target": "typography",
                    "scope": "project",
                    "desired": "标题用黑体",
                    "reason": "明确偏好",
                }
            ]
        }

    monkeypatch.setattr(studio_engine, "ask", ask)
    payload = {"note": "以后标题用黑体", "scope": "project", "request_id": "test"}
    for _ in range(2):
        client.post(url + "auto-memory/direct", json=payload).raise_for_status()
    assert len(calls) == 1 and calls[0]["direct"] and calls[0]["requested_scope"] == "project"
    assert (
        client.post(url + "auto-memory/direct", json=dict(payload, scope="global")).status_code
        == 409
    )
    assert not memory.rules(owner)
    entry = client.get(url + "memory").json()["auto"][0]
    item = entry["items"][0]
    assert item["quote"] == "标题用黑体"
    client.post(
        url + "auto-memory", json={"source": entry["source"], "key": item["key"], "op": "accept"}
    ).raise_for_status()
    (rule,) = memory.rules(owner)
    assert rule["kind"] == "preference" and rule["selector"] == w.store.root.name


@pytest.mark.parametrize(
    "change",
    [{"kind": "unknown"}, {"quote": "上次评价"}, {"scope": "global"}, {"target": "layout"}],
)
def test_guard(change):
    proposal = {
        "kind": "feedback",
        "quote": "原话",
        "scope": "project",
        "target": "motion",
        "op": "UPDATE",
        "id": "a",
        "desired": "改动",
        "reason": "原因",
    }
    proposal.update(change)
    with pytest.raises(ValueError):
        auto.proposals(
            {"items": [proposal]},
            ["x"],
            {"a": {"scope": "project", "target": "motion"}},
            {"feedback": "原话", "revision": "上次评价", "requested_scope": "project"},
        )
