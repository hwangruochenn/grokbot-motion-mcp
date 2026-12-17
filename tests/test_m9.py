import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.observability import Ledger
from perihelion.observability.api import router
from perihelion.observability.evaluation import replay
from perihelion.observability.evidence import evidence
from perihelion.observability.tracing import enqueue, flush, langfuse_send
from perihelion.runtime.review8 import event, migrate


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "job" / "job.json"
    path.parent.mkdir()
    d = {"id": "job", "stage": 1, "studio8": True, "parts": [{"ms": 1000}], "brief": {}}
    migrate(d)
    return Ledger(tmp_path / "ledger.db"), path, d


def sync(l, path, d):
    path.write_text(json.dumps(d))
    return l.ingest(path)


def test_m8(setup):
    l, path, d = setup
    assert sync(*setup) == 2
    assert Ledger(l.path).ingest(path) == 0
    w = d["workflow_run_id"]
    app = FastAPI()
    app.include_router(router(l))
    assert len(TestClient(app).get(f"/m9/runs/{w}/timeline").json()) == 2
    d["outbox"].pop()
    with pytest.raises(ValueError):
        sync(*setup)
    assert len(l.timeline(w)) == 2 and l.rows("SELECT * FROM gaps")


def test_adoption(setup):
    l, _path, d = setup
    w = d["workflow_run_id"]
    p = d["parts"][0]
    event(d, "candidate_viewed", p, candidate_id="A", retrieval_id="r")
    event(d, "reference_attached", p, to="B")
    event(d, "revision_undone", p)
    event(d, "plan_approved", p)
    action = {
        "card_uid": "A",
        "version_hash": "h",
        "mode": "partial",
        "action_indices": [1],
        "retrieval_id": "r",
        "candidate_id": "A",
    }
    payload = {
        "request_sha256": "a" * 64,
        "sha256": "b" * 64,
        "errors": [],
        "status": "export_verified",
        "segments": [
            {
                "segment_id": p["segment_id"],
                "revision_id": p["revision_id"],
                "approved": True,
                "locked": True,
                "source_actions": [action],
            }
        ],
    }
    event(d, "export_verified", actor="system", **payload)
    sync(*setup)
    assert not evidence(l, w)
    event(d, "export_committed", **payload)
    event(d, "export_committed", **payload)
    sync(*setup)
    result = evidence(l, w)
    assert (
        len(result) == 1
        and result[0]["actions"][0]["action_indices"] == [1]
        and result[0]["actions"][0]["viewed"]
    )
    event(d, "export_revoked", **payload)
    sync(*setup)
    assert not evidence(l, w)
    event(d, "revision_created", {**p, "revision_id": "r2"})
    event(d, "export_verified", actor="system", **payload)
    event(d, "export_committed", **payload)
    sync(*setup)
    assert not evidence(l, w)


def test_m7(setup):
    l, _path, _d = setup
    sync(*setup)

    class Store:
        def events(self, run, after, limit):
            e = {
                "schema_version": "run_event.v1",
                "event_id": run + str(after),
                "run_id": run,
                "seq": after + 1,
                "project_id": "demo",
                "group_id": "g0",
                "revision": 1,
                "step_id": None,
                "attempt_id": None,
                "execution": "mock",
                "actor": "tool",
                "type": "tool_blocked",
                "at": "2026-12-14T01:00:00Z",
                "payload": {},
            }
            return {"items": [e], "next_after": after + 1}

    store = Store()
    for i in ("a", "b"):
        with l.transaction() as db:
            l._link(db, i, i, i)
        for _ in range(2):
            assert l.pull(store, i, i, "s", "r") == 1
        assert [x["seq"] for x in l.timeline(i)] == [1, 2]
    with pytest.raises(ValueError):
        l.pull(store, "a", "b", "s", "r")
    assert len(l.timeline("a")) == 2


def test_trace(setup, monkeypatch):
    l = setup[0]
    monkeypatch.delenv("PERIHELION_LANGFUSE_ENABLED", raising=False)
    enqueue(l, "SECRET", "SECRET", "m4.rank", 100)
    assert flush(l, langfuse_send, 0) == 0
    monkeypatch.setenv("PERIHELION_LANGFUSE_ENABLED", "1")
    assert flush(l, lambda *_: False, 0) == 0
    for k in ("BASE_URL", "PUBLIC_KEY", "SECRET_KEY"):
        monkeypatch.setenv("LANGFUSE_" + k, "https://example.invalid")

    def post(url, json, **kwargs):
        trace, span = json["batch"]
        assert "SECRET" not in str(json)
        assert trace["body"]["id"] == span["body"]["traceId"]

        class Ack:
            def raise_for_status(self):
                pass

            def json(self):
                return {"successes": json["batch"]}

        return Ack()

    monkeypatch.setattr("httpx.post", post)
    assert flush(l, langfuse_send, 1) == 0
    assert flush(l, langfuse_send, 2) == 1
    assert flush(l, langfuse_send, 3) == 0


def test_empty(tmp_path):
    p = tmp_path / "empty.json"
    p.write_text('{"queries":[]}')
    assert replay(p, tmp_path)["metrics"]["hit@1"]["rate"] is None
