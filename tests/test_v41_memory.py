import hashlib
import json
import re
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from test_v4_a import make, ready

from perihelion.runtime import memory as m
from perihelion.runtime.studio_host import COOKIE, install


def seed(owner, version=1):
    with sqlite3.connect(owner / "taste.db") as db:
        db.execute("CREATE TABLE IF NOT EXISTS selections(id TEXT PRIMARY KEY,body TEXT)")
        entry = {"version":version,"clips":[{"start": 0,"end": 1000,"clip_uid": "abc",
                 "clip_version": version,"note": "截图里把10倍放大","facets": ["运动"]}]}
        db.execute("INSERT OR REPLACE INTO selections VALUES('card1',?)",(json.dumps(entry),))
    return next(iter(m.evidence(owner)))


def rule(key, scope="global", selector="*", target="focus", text="zoom"):
    return {"id": key,"version": 1,"scope": scope,"selector": selector,"target": target,"desired": text}


def test_priority_conflict_and_abstention():
    entries = [rule("a"), rule("b","scene","demo",text="no zoom"),
               rule("c","scene","demo",text="zoom again"),rule("d",target="layout",text="grid")]
    result = m.resolve_context(entries,"p",scenes=["demo"])
    assert [x["id"] for x in result["effective"]] == ["d"]
    assert len(result["conflicts"]) == 2
    entries.extend([rule("e","clip","clip@1"),rule("f","project","p")])
    result = m.resolve_context(entries,"p",scenes=["demo"],clips=["clip@1"])
    assert result["effective"][0]["id"] == "f" and not result["conflicts"]
    assert m.resolve_context(entries,"q",clips=["clip@1"])["effective"][0]["id"] == "e"
    assert len(m.resolve_context(entries,"q",current={"focus":"none"})["effective"]) == 1
    assert len(m.resolve_context([rule(str(i),target=str(i)) for i in range(6)],"p")["effective"]) == 3


def test_history_and_pause(tmp_path):
    key = seed(tmp_path)
    args = {"evidence_ids": [key],"target": "focus","desired": "focus the label","scope": "clip"}
    draft = m.decide(tmp_path,"p",m.Decision(op="save",**args))
    assert not m.catalog(tmp_path,None)
    active = m.decide(tmp_path,"p",m.Decision(op="confirm",id=draft["id"],version=1,**args))
    entries = m.catalog(tmp_path,None)
    assert m.resolve_context(entries,"q",clips=["abc@1"])["effective"]
    assert not m.resolve_context(entries,"q",clips=["abc@2"])["effective"]
    pause = m.Decision(op="pause",id=active["id"],version=2)
    m.decide(tmp_path,"p",pause)
    assert not m.catalog(tmp_path,None)
    assert m.rules(tmp_path,active["at"])[0]["status"] == "active"
    with pytest.raises(HTTPException):
        m.decide(tmp_path,"p",pause)
    seed(tmp_path,2)
    with pytest.raises(HTTPException):
        m.decide(tmp_path,"p",m.Decision(op="resume",id=active["id"],version=3))


def test_legacy_pattern_and_snapshot(tmp_path):
    w = make(tmp_path)
    task, = ready(w)
    prefs = SimpleNamespace(list=lambda _: [{"preference_id": "x","version": 3,"scope": "pattern",
                          "selector": {"pattern_id":"entry"},"rule": {"instruction":"先看清楚"}}])
    entries = m.catalog(tmp_path,prefs)
    assert not m.resolve_context(entries,"p",text="画面静止")["effective"]
    state = w.snapshot()
    state["segment_scenes"] = {"seg":["hook"]}
    batch = m.shot_context(entries,state,task)
    assert batch["0"]["effective"][0]["desired"] == "先看清楚"
    m.record(w,task.attempt_id,batch)
    m.record(w,task.attempt_id,{})
    assert m.contexts(w)[0]["items"] == batch
    assert state["version"] == w.snapshot()["version"]


def test_owner_bound_memory(tmp_path):
    app=FastAPI()
    install(app,tmp_path)
    client=TestClient(app,headers={"X-Studio":"creator"})
    cookie="a"*64
    key="d"*32
    owner=tmp_path/hashlib.sha256(cookie.encode()).hexdigest()
    root=owner/key
    root.mkdir(parents=True)
    (root/"brief.json").write_text("{}")
    source=seed(owner)
    url=f"/v4/jobs/{key}/memory"
    client.cookies.set(COOKIE,cookie)
    res=client.get(url)
    assert res.status_code==200 and res.json()["evidence"][0]["id"]==source
    cmd={"op": "confirm","desired": "Zoom","scope": "global","evidence_ids": [source]}
    assert client.post(url,json=cmd).status_code==200
    assert client.get(url).json()["rules"][0]["desired"]=="Zoom"
    assert client.post(url,json=dict(cmd,evidence_ids=["bad"])).status_code==409
    client.cookies.clear()
    assert client.get(url).status_code==404 and client.post(url,json=cmd).status_code==404


def test_proposal_limits():
    d=m.draft({"note": "07s到10s的可视化动效很好看","duration": 18901})
    assert d["interval"] == [7000,10000] and not d["desired"]
    assert "10" not in m.draft({"note": "把图片里10倍放大"})["desired"]
    assert not m.draft({"note": "不要放大图片里的数字"})["desired"]


def test_thread_does_not_resume_after_memory_change(tmp_path):
    from test_v4_a import send

    from perihelion.runtime.session import MockSession
    w = make(tmp_path)
    send(w,"start")
    session = MockSession()
    a = w.run_turn(session,"first",memory_digest="abc")
    b = w.run_turn(session,"next",memory_digest="abc")
    c = w.run_turn(session,"after pause",memory_digest="xyz")
    assert a["thread_id"] == b["thread_id"] != c["thread_id"]


def test_scope_impact_and_conflicts(tmp_path):
    from perihelion.runtime.store import Store
    from perihelion.runtime.workflow_v4 import Workflow
    job = "f"*32
    w = Workflow(Store(tmp_path/job),job,job,job)
    key = seed(tmp_path)
    args = {"op": "confirm","scope": "scene","scene": "demo","target": "focus","evidence_ids": [key]}
    m.decide(tmp_path,job,m.Decision(**args,desired="zoom"))
    snapshot = m.resolve_context(m.catalog(tmp_path,None),job,scenes=["demo"])
    m.record(w,"attempt",{"shot":snapshot})
    m.decide(tmp_path,job,m.Decision(**args,desired="no zoom"))
    rows = m.panel(w)["rules"]
    assert rows[0]["usage"][0]["job"] == job
    assert rows[0]["opposing"] == ["no zoom"]
    assert not m.resolve_context(m.catalog(tmp_path,None),job,scenes=["demo"])["effective"]


def test_memory_budget_ablation():
    from perihelion.evaluation import memory_budget_bench as bench

    report = bench.run()
    assert report == bench.run() and bench.passed(report)
    assert len({r["id"] for r in report["rows"]}) == 15
    old = report["methods"]["legacy_top3"]["metrics"]
    assert old["synonym_recall"]["value"] == 0
    for kind, entries, targets, _, text, labels in bench.cases():
        if kind != "synonym_structured_targets":
            continue
        assert not any(re.search(pattern, text) for pattern in m.PATTERNS.values())
        assert all(not m._terms(text) & m._terms(row["desired"]) for row in entries)
        for tags, expected in [((), False), (labels, True)]:
            result = m.resolve_context(entries, "p", text=text, action_targets=tags)
            assert (targets[0] in {r["target"] for r in result["effective"]}) == expected
    assert old["gate_accuracy"]["value"] == 1
    assert old["pinned_retention_rate"]["value"] < 1
    assert old["over_budget_rate"]["numerator"] == 3


def test_action_target_fallback_and_pattern():
    rows = [rule("t", "pattern", "timing", "timing"), rule("x", "pattern", "unknown", "x")]
    old = m.resolve_context(rows, "p", text="依次停留")
    assert old["effective"][0]["id"] == "t"
    assert old == m.resolve_context(rows, "p", text="依次停留", action_targets=[])
    assert not m.resolve_context(rows, "p", text="略作停顿")["effective"]
    result = m.resolve_context(rows, "p", text="略作停顿", action_targets=["unknown", "timing"])
    assert [r["id"] for r in result["effective"]] == ["t"]
    lexical = [rule("a", target="entry", text="天空"), rule("b", target="color", text="海洋")]
    assert m.resolve_context(lexical, "p", text="海洋", max_soft_rules=1)["effective"][0]["id"] == "b"


def test_packing_and_utility():
    rows = [dict(rule("a", target="entry", text="长"*4), evidence_count=5),
            rule("b", target="timing", text="停留"), rule("c", target="color", text="红")]
    result = m.resolve_context(rows, "p", soft_budget_bytes=9)
    assert {x["id"] for x in result["effective"]} == {"b","c"}
    assert result["skipped"][0]["reason"] == "budget"
    for text, expected in [("", "a"), ("停留", "b"), ("配色", "c"), ("红色停留", "b")]:
        assert m.resolve_context(rows,"p",text=text,max_soft_rules=1)["effective"][0]["id"] == expected
    pinned = [rule(str(i),"project","p",str(i),"字") for i in range(4)]
    assert len(m.resolve_context(pinned+rows,"p")["effective"]) == 7
    assert len(m.resolve_context(pinned,"p",max_total_bytes=9)["effective"]) == 3


def test_memory_prefix_across_shots(tmp_path, monkeypatch):
    from perihelion.runtime.context_budget import RequestData, pack

    rows = [dict(rule(t,target=t),status="active",evidence=["private"]) for t in ("motion","timing")]
    monkeypatch.setattr(m,"rules",lambda owner: rows)
    entries = m.catalog(tmp_path,None)
    assert entries[0]["evidence_count"] == 1
    catalog = [rule(t,target=t) for t in ("motion","timing")]
    stats = []
    for text,target in [("旋转","motion"),("等待","timing")]:
        selected = m.resolve_context(entries,"p",text=text,max_soft_rules=1)["effective"]
        assert selected[0]["target"] == target and "evidence_count" not in selected[0]
        prompt, info = pack("",RequestData(trimming={},catalog=catalog,
            rules=[{"shot_preferences":{"s":selected}}]))
        assert "evidence_count" not in prompt and "private" not in prompt
        stats.append(info)
    assert stats[0]["prefix_digest"] == stats[1]["prefix_digest"]
    assert stats[0]["prompt_digest"] != stats[1]["prompt_digest"]
