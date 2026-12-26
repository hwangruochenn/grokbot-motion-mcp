import json
import sqlite3
from threading import Thread

import pytest
from fastapi import HTTPException
from test_memory_search import cases
from test_v41_memory import rule, seed
from test_v41_reviews import produce

from perihelion.config import Settings
from perihelion.runtime import consolidation, memory, memory_search, studio_engine
from perihelion.runtime import memory_routing as route
from perihelion.runtime.context_budget import RequestData, pack

pytest_plugins = ["test_auto_memory"]


def test_core_budget_and_legacy_overflow(tmp_path, monkeypatch):
    source = seed(tmp_path)

    def save(text, tier="core"):
        return memory.decide(
            tmp_path,
            "p",
            memory.Decision(
                op="confirm", scope="global", evidence_ids=[source], tier=tier, desired=text
            ),
        )

    monkeypatch.setattr(memory, "get_settings", lambda: Settings(memory_core_chars=5))
    first = save("大标题")
    with pytest.raises(HTTPException, match="超出"):
        save("白背景")
    assert len(memory.history(tmp_path)) == 1
    saved = save("白背景", "archive")
    assert saved["tier"] == "archive"
    memory.decide(tmp_path, "p", memory.Decision(op="pause", id=first["id"], version=1))
    save("黑体字")
    with pytest.raises(HTTPException, match="超出"):
        memory.decide(tmp_path, "p", memory.Decision(op="resume", id=first["id"], version=2))
    memory.decide(
        tmp_path, "p", memory.Decision(op="resume", id=first["id"], version=2, tier="archive")
    )
    with sqlite3.connect(tmp_path / "learning.db") as db:
        db.execute("UPDATE v41_suggestions SET body=json_remove(body,'$.tier')")
    rows = memory.rules(tmp_path)
    assert [r["tier"] for r in rows] == ["core", "archive", "archive"]
    assert rows[1]["overflow"] and rows[2]["overflow"]


def test_archive_ranks_only_matches_and_respects_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_search.clip_search, "embeddings", lambda *a, **kw: pytest.fail())
    entries = [
        {**rule("core", text="无衬线"), "tier": "core"},
        {**rule("relevant", text="标注增长倍数"), "tier": "archive"},
        {**rule("unrelated", text="夜景城市"), "tier": "archive"},
        {**rule("private", "project", "another", text="标注增长倍数"), "tier": "archive"},
    ]
    batch = cases()

    def select():
        result = route.resolve(
            object(),
            "ref",
            entries,
            "p",
            batch,
            policy=route.DIRECT,
            cfg=Settings(memory_top_k=2),
            owner=tmp_path,
        )
        return {r["id"] for r in result["s"]["effective"]}

    assert select() == {"core", "relevant"}
    batch["s"]["context"]["narration"] = ""
    batch["s"]["match"]["text"] = ""
    assert select() == {"core"}


def test_suggested_tier_can_be_overridden(studio_auto, monkeypatch):
    w, owner, client, url = studio_auto
    produce(w)

    def ask(worker, directory, role, data):
        if role == "auto_memory":
            return {
                "items": [
                    {
                        "kind": "technique",
                        "quote": data["feedback"],
                        "fact": "静态展示",
                        "intent": "remember",
                    }
                ]
            }
        assert role == "memory_update"
        return {
            "items": [
                {
                    "op": "ADD",
                    "index": 0,
                    "desired": "静态展示",
                    "tier": "archive",
                    "reason": "专项",
                    "scope": "global",
                }
            ]
        }

    monkeypatch.setattr(studio_engine, "ask", ask)
    client.post(
        url + "auto-memory/direct",
        json={"note": "以后静态展示", "scope": "global", "request_id": "test"},
    ).raise_for_status()
    entry = client.get(url + "memory").json()["auto"][0]
    item = entry["items"][0]
    assert item["cmd"]["tier"] == "archive"
    payload = {"op": "accept", "source": entry["source"], "key": item["key"], "tier": "core"}
    client.post(url + "auto-memory", json=payload).raise_for_status()
    info = client.get(url + "memory").json()
    assert info["profile"] == {"motion": [memory.rules(owner)[0]["id"]]}
    assert info["capacity"]["used"] == 4


@pytest.mark.parametrize("stale", [True, False])
def test_periodic_merge_is_reviewed_and_atomic(studio_auto, monkeypatch, stale):
    w, owner, client, url = studio_auto
    produce(w)
    source = seed(owner)

    def ask(worker, folder, role, data):
        assert role == "memory_consolidate"
        first, second = data["rules"]
        assert "evidence" not in first
        return {
            "items": [
                {
                    "id": first["id"],
                    "merge_ids": [second["id"]],
                    "tier": "archive",
                    "condition": "",
                    "desired": "柔和推进",
                    "exception": "",
                    "problem": "",
                    "reason": "同类动作",
                }
            ]
        }

    monkeypatch.setattr(studio_engine, "ask", ask)
    monkeypatch.setattr(consolidation, "get_settings", lambda: Settings(memory_consolidate_every=2))

    class InlineThread(Thread):
        def start(self):
            self.run()

    monkeypatch.setattr(consolidation, "Thread", InlineThread)
    for i, text in enumerate(["缓慢推进", "柔和推近"]):
        client.post(
            url + "memory", json={"op": "confirm", "desired": text, "evidence_ids": [source]}
        ).raise_for_status()
        sweep = client.get(url + "memory").json()["consolidation"]
        assert sweep["state"] == ("ready" if i else "idle")
    one, two = memory.rules(owner)
    assert one["version"] == two["version"] == 1
    payload = {"run": sweep["run"], "key": sweep["items"][0]["key"], "op": "accept"}
    if stale:
        client.post(
            url + "memory", json={"op": "pause", "id": one["id"], "version": 1}
        ).raise_for_status()
        assert client.post(url + "memory/consolidate", json=payload).status_code == 409
        assert memory.rules(owner)[1]["status"] == "active"
        payload["op"] = "dismiss"
    client.post(url + "memory/consolidate", json=payload).raise_for_status()
    assert client.post(url + "memory/consolidate", json=payload).status_code == 409
    if not stale:
        main, other = memory.rules(owner)
        assert main["tier"] == "archive" and main["desired"] == "柔和推进"
        assert other["status"] == "paused"
        assert main["version"] == other["version"] == 2


@pytest.mark.parametrize("director", [True, False])
def test_index_exposes_core_and_only_indexes_archive(director):
    first = {**rule("base", text="CORE_BODY"), "tier": "core"}
    second = {**rule("map", text="ARCHIVE_BODY"), "condition": "route map", "tier": "archive"}
    mapping = {"s": [first, second], "t": [first]}
    inputs = (
        {"confirmed_principles": mapping}
        if director
        else {"rules": [{"shot_preferences": mapping}], "catalog": [first, second]}
    )
    data = RequestData(trimming={}, direct_units=["s", "t"], indexed=True, **inputs)
    prompt, _ = pack("", data)
    assert prompt.count("CORE_BODY") == 1 and "ARCHIVE_BODY" not in prompt
    assert json.loads(prompt[prompt.index("{") :])["preference_catalog"] == [first]
    index = data.memory_index
    assert index.rows == {"M1": second}
    contexts = {"s": {"effective": [first, second], "skipped": []}}
    assert index.snapshot(contexts)["s"]["effective"] == [first]
    index.respond({"tool": "read_memory", "arguments": {"ids": ["M1"]}})
    assert index.snapshot(contexts)["s"]["effective"] == [first, second]


def test_hybrid_core_does_not_compete_with_archive(tmp_path):
    entries = [
        {**rule("base", text="标题"), "tier": "core"},
        {**rule("data", text="报告"), "tier": "archive"},
        {**rule("sky", "project", "p", text="星空"), "tier": "archive"},
    ]
    results = route.resolve(
        object(),
        "ref",
        entries,
        "p",
        cases(),
        policy=route.HYBRID,
        cfg=Settings(_env_file=None, memory_top_k=1, embed_api_key=""),
        owner=tmp_path,
    )
    assert {r["id"] for r in results["s"]["effective"]} == {"base", "data"}
