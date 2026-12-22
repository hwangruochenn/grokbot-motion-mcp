import json
import sys

import pytest

from perihelion.evaluation import __main__ as cli
from perihelion.evaluation import enhanced_retrieval_bench as bench
from perihelion.evaluation import live
from perihelion.evaluation import scene_graders as scene
from perihelion.runtime.clip_search import quantitative


@pytest.mark.parametrize("key,label,result", list(scene.fixtures()))
def test_calibration(key, label, result):
    assert label == result, key


def test_quota_and_channels():
    q = bench.quota()
    assert len(q["rows"]) == 40
    for r in q["rows"]:
        assert len(r["order"]) == 10
        assert sum(i > 10 for i in r["order"]) == int(r["method"])
    assert not quantitative("2026年1月5日 GPT-4.1 与 GPT-5.2")
    assert quantitative("2秒与5秒")
    c = bench.clip()
    assert len(c["methods"]) == 5
    assert all(m["metrics"]["Chart-block"]["value"] == 1 for m in c["methods"].values())
    assert c["methods"]["RRF"]["metrics"]["Hit@3"]["value"] > 0


def test_explicit_budget(monkeypatch):
    monkeypatch.setattr(live, "run", lambda n: pytest.fail("unexpected live call"))
    for args in [[], ["--confirm"], ["--confirm-budget", "--max-calls", "28"]]:
        monkeypatch.setattr(sys, "argv", ["eval", "live-codex", *args])
        with pytest.raises(SystemExit):
            cli.main()
    assert "live-codex" not in cli.RUNNERS


def test_mock_session_resume(tmp_path, monkeypatch):
    path = tmp_path / "live.json"
    calls = []
    patches = iter(live.cases("repair_bench.jsonl"))

    class FakeRPC:
        def __init__(self, *args):
            self.proc = self

        def kill(self):
            pytest.fail("timeout")

        def close(self):
            pass

        def notify(self, *args):
            pass

        def call(self, method, params):
            if method == "thread/start":
                assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
                assert params["model"] == "mock"
                return {"thread": {"id": "id"}}
            if method == "turn/start":
                calls.append(params["input"][0]["text"])
                return {"turn": {"id": "turn"}}

        def subscribe(self, after):
            answer = next(patches)["patch"] if len(calls) <= 15 else {"actions": ["highlight"]}
            yield {
                "method": "item/completed",
                "params": {"item": {"type": "agentMessage", "text": json.dumps(answer)}},
            }
            yield {
                "method": "turn/completed",
                "params": {"turn": {"id": "turn", "status": "completed"}},
            }

    monkeypatch.setattr(live, "StdioRPC", FakeRPC)
    live.collect(path, "mock", 2, live.ask)
    assert len(calls) == 2
    live.collect(path, "mock", 27, live.ask)
    assert len(calls) == 27
    report = live.summary(path)
    assert report["methods"]["repair"]["metrics"]["1-Pass Live Repair Rate"]["value"] == 1
    assert report["methods"]["always"]["metrics"]["Violation Rate"]["value"] == 0.5
    assert calls[15] == calls[16] and calls[19] != calls[20]
    assert live.grade({}, "bad")["status"] == "invalid_json"
    assert live.grade({}, "{}")["status"] == "invalid_plan"
    assert live.grade(live.cases("repair_bench.jsonl")[0], "{}")["status"] == "invalid_patch"


def test_interrupted(tmp_path, monkeypatch):
    path = tmp_path / "live.json"
    monkeypatch.setattr(live, "trials", lambda model: [("R01", "safe", {}, {})])

    def fail(*args):
        raise TimeoutError("private")

    with pytest.raises(TimeoutError):
        live.collect(path, "mock", 1, fail)
    assert "private" not in path.read_text()
    live.collect(path, "mock", 1, fail)
    with pytest.raises(ValueError):
        live.collect(path, "changed", 1, fail)
