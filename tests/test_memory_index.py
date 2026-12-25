from test_v41_memory import rule

from perihelion.config import Settings
from perihelion.runtime import memory_routing as route
from perihelion.runtime.context_budget import RequestData, pack
from perihelion.runtime.session import AppSession


def test_directory_does_not_inject_bodies(tmp_path):
    cfg = Settings(memory_mode="index")
    assert route.strategy(cfg, None) == route.INDEX
    foo = dict(rule("a", text="PRIVATE_A"), condition="report")
    bar = dict(rule("b", text="PRIVATE_B"), condition="chart")
    rows = {"s1": [foo, bar], "s2": [foo]}
    for props in [
        {"confirmed_principles": rows},
        {"catalog": [foo, bar], "rules": [{"shot_preferences": rows}, {"other": True}]},
    ]:
        data = RequestData(trimming={}, indexed=True, **props)
        idx = data.memory_index
        text, _ = pack("", data)
        assert "PRIVATE_" not in text and "report" in text
        assert idx.directory["M1"]["for"] == ["s1", "s2"]
        for ids in [["M1", "unknown"], [], [None], ["M1"] * 33]:
            assert not idx.respond({"tool": "read_memory", "arguments": {"ids": ids}})["success"]
        assert not idx.reads
        response = idx.respond({"tool": "read_memory", "arguments": {"ids": ["M1"]}})
        assert "PRIVATE_A" in str(response) and "PRIVATE_B" not in str(response)
        record = idx.snapshot({"s1": {"effective": [foo, bar], "skipped": []}})
        assert record["s1"]["effective"] == [foo]
        assert record["s1"]["skipped"][0]["reason"] == "unread"

    class RPC:
        def call(self, name, params):
            if name == "thread/start":
                assert params["dynamicTools"] == [idx.spec]
                return {"thread": {"id": "t"}}
            if name == "turn/start":
                return {"turn": {"id": "a"}}

        def notify(self, *args):
            pass

    session = AppSession(RPC(), tmp_path)
    session.memory_index = idx
    session.start("producer", text)
    assert session.rpc.memory_access == ("t", idx)
