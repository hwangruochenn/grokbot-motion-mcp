import json

import pytest

from perihelion.observability import Ledger, tracing
from perihelion.observability.v4 import detail, receive
from perihelion.preferences import Preferences


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "test.db")


def event(i=1):
    return {
        "schema": "event.v1",
        "seq": i,
        "event_id": f"e{i}",
        "at": "2026-12-15T14:00:00Z",
        "project_id": "p",
        "workflow_id": "w",
        "job_id": "j",
        "run_id": "r",
        "actor": "user",
        "type": "edit_recorded",
        "revision_id": "v2",
        "payload": {
            "card_uid": "c",
            "instruction": "慢一点",
            "authorization": "private",
            "candidates": [{"scores": {"semantic": 0.8}, "api_key": "private"}],
        },
    }


def test_replay(ledger):
    assert receive(ledger, "A", event(3))["gap"] == [1, 2]
    eid = receive(ledger, "A", event())["event_id"]
    with pytest.raises(ValueError):
        Preferences(ledger).propose("w", [eid], {"speed": "slow"}, "global")
    assert (
        receive(
            Ledger(ledger.path), "A", event(3), lambda a, b: [event(i) for i in range(a + 1, b + 1)]
        )["added"]
        == 1
    )
    assert not ledger.rows("SELECT * FROM v4_missing")
    assert receive(ledger, "A", event())["added"] == 0
    assert receive(ledger, "B", event())["event_id"] != eid
    assert len(ledger.timeline("w")) == 4
    with pytest.raises(ValueError):
        receive(ledger, "A", dict(event(), type="changed"))
    body = detail(ledger, eid)
    assert "private" not in json.dumps(body)
    assert body["payload"]["candidates"][0]["scores"] == {"semantic": 0.8}
    assert not body["payload"]["cost_available"]


def test_scope(ledger):
    service = Preferences(ledger)
    ids = [receive(ledger, "D", event())["event_id"]]
    assert service.propose("w", ids, {"speed": "once"}) is None
    assert not service.list()

    def add(scope, selector, value):
        p = service.propose("w", ids, {"speed": value}, scope, selector)
        assert p["status"] == "candidate"
        return service.change(p["preference_id"], "confirm", 1)["preference_id"]

    with pytest.raises(ValueError):
        add("card", {"card_uid": "other"}, "wrong")
    add("global", {}, "normal")
    add("pattern", {"pattern_id": "bounce"}, "fast")
    add("card", {"card_uid": "c"}, "slow")
    add("project", {}, "slower")

    def speed(project, card, pattern=None, current=None):
        return service.recall(project, card_uid=card, pattern_id=pattern, current=current)[
            "effective"
        ]["speed"]

    assert speed("p", "c") == "slower"
    assert speed("p", "c", current={"speed": "now"}) == "now"
    assert speed("other", "c", "bounce") == "slow"
    assert speed("other", "d", "bounce") == "fast"
    assert speed("other", "d") == "normal"
    pid = add("card", {"card_uid": "c"}, "special")
    result = service.recall("other", card_uid="c")
    assert not result["effective"] and len(result["conflicts"]["speed"]) == 2
    service.change(pid, "pause", 2)
    assert speed("other", "c") == "slow"
    with pytest.raises(ValueError):
        service.change(pid, "confirm", 2)
    service.change(pid, "confirm", 3)
    service.change(pid, "delete", 4)
    assert speed("other", "c") == "slow"
    assert "special" not in str(service.list()) + str(ledger.rows("SELECT body FROM events"))


def test_rejection(ledger):
    service = Preferences(ledger)
    ids = [receive(ledger, "D", event(i))["event_id"] for i in (1, 2)]

    def propose():
        return service.propose("w", ids, {"color": "blue"}, "global")

    service.change(propose()["preference_id"], "reject", 1)
    assert propose()["status"] == "rejected"
    assert not service.recall("p")["effective"]
    assert len(ledger.timeline("w")) == 4


def test_transport(ledger, monkeypatch):
    sent = []

    def send(summary, at):
        sent.append(summary)
        return True

    monkeypatch.delenv("PERIHELION_LANGFUSE_ENABLED", raising=False)
    tracing.enqueue(ledger, "private", "private", "m4.rank", 15)
    assert tracing.flush(ledger, send, 0) == 0 and not sent
    monkeypatch.setenv("PERIHELION_LANGFUSE_ENABLED", "1")
    assert tracing.flush(ledger, send, 1) == 1
    assert "private" not in str(sent)
